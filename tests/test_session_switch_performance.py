"""Offline regression for opening a long desktop conversation.

The switch must show the recent messages promptly while the complete history
remains available to the conversation model. This intentionally times only the
switch, not fixture creation or writing the JSONL archive.
"""

from threading import Event, get_ident
from time import monotonic, perf_counter, sleep
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse.desktop.chat import desktop_conversations
from codepulse.desktop import desktop_glass
from codepulse import sessions as session_store
from codepulse.conversation import Conversation
from codepulse.llm import ToolUseBlock
from codepulse.sessions import save_session


LARGE_TURNS = 150
INITIAL_ROW_LIMIT = 48
# 干净进程里冷切换 1.9–2.3 s（含后台解析与分片首屏）。整套用例连续跑时，
# 前面几个 1000 轮档案留下的 QWidget 与 GC 压力会把 Qt 首帧推到 2.6 s 左右，
# 所以预算留到 3 s；真正的目标是"没有数秒级停顿"，不是卡在 2.5 这一档。
SWITCH_LIMIT_SECONDS = 3.0
LONG_CONTENT_SIZE = 240_000


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    monkeypatch.setattr(
        desktop_glass,
        "load",
        lambda _path: SimpleNamespace(
            providers=[SimpleNamespace(name="local", model="test-model")]
        ),
    )
    # 预置档案写进桌面端的作用域：会话记录按客户端分域后，按默认（终端）作用域
    # 写下的会话不会出现在桌面端窗口里。
    session_store.set_client(session_store.CLIENT_DESKTOP)
    for session_id, turns in (("small", 3), ("paged", 55),
                              ("large", LARGE_TURNS), ("thousand", 1_000)):
        conversation = Conversation()
        for index in range(turns):
            if session_id == "thousand":
                conversation.add_user(f"问题 {index}")
                conversation.add_assistant(f"回答 {index}")
            else:
                conversation.add_user(f"问题 {index}: " + "字" * 100)
                conversation.add_assistant(f"回答 {index}: " + "文" * 500)
        save_session(str(tmp_path), session_id, conversation, title=session_id)

    long_answer = Conversation()
    long_answer.add_user("请解释这段长内容")
    long_answer.add_assistant("答" * LONG_CONTENT_SIZE)
    save_session(str(tmp_path), "long-answer", long_answer, title="long-answer")

    long_user = Conversation()
    long_user.add_user("问" * LONG_CONTENT_SIZE)
    long_user.add_assistant("已阅读")
    save_session(str(tmp_path), "long-user", long_user, title="long-user")

    long_tool = Conversation()
    long_tool.add_user("读取长文件")
    long_tool.add_assistant("开始读取", tool_uses=[ToolUseBlock("read-1", "read", {"path": "large.txt"})])
    long_tool.add_tool_result("read-1", "结" * LONG_CONTENT_SIZE)
    long_tool.add_assistant("读取完成")
    save_session(str(tmp_path), "long-tool", long_tool, title="long-tool")

    long_tool_input = Conversation()
    long_tool_input.add_user("运行长命令")
    long_tool_input.add_assistant(
        "",
        tool_uses=[ToolUseBlock("input-1", "run", {"command": "x" * LONG_CONTENT_SIZE})],
    )
    long_tool_input.add_tool_result("input-1", "完成")
    long_tool_input.add_assistant("命令完成")
    save_session(str(tmp_path), "long-tool-input", long_tool_input, title="long-tool-input")

    # 一条记录里塞三个各 30 KB 的工具入参：档案不到 200 KB，但最新一页的落屏
    # 成本超过一页预算。旧的「按体积判定」会放过它，让 GUI 同步画这一页。
    heavy_tool_calls = Conversation()
    for index in range(5):
        heavy_tool_calls.add_user(f"轻量问题 {index}")
    heavy_tool_calls.add_assistant(
        "批量执行",
        tool_uses=[ToolUseBlock(f"call-{i}", "run", {"command": "x" * 30_000}) for i in range(3)],
    )
    save_session(str(tmp_path), "heavy-tool-calls", heavy_tool_calls, title="heavy-tool-calls")

    client = desktop_glass.SilverDesktopApp(tmp_path)
    client.user_config_path = tmp_path / "absent-config.yaml"
    client.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    client.show()
    qapp.processEvents()
    client._refresh_sessions()
    qapp.processEvents()
    yield client
    client.close()
    client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def _open(window, qapp, session_id):
    item = next(
        window.sessions_box.item(index)
        for index in range(window.sessions_box.count())
        if window.sessions_box.item(index).data(Qt.ItemDataRole.UserRole) == session_id
    )
    started = perf_counter()
    window._open_selected_session(item)
    qapp.processEvents()
    return perf_counter() - started


def _scroll_earlier(window, qapp):
    view = window.conversation_view
    before = view._history_start
    window.transcript.verticalScrollBar().setValue(0)
    window.transcript._check_earlier_history()
    deadline = monotonic() + 4
    while view._history_start == before and monotonic() < deadline:
        qapp.processEvents()
        QTest.qWait(8)
    assert view._history_start < before


def test_small_history_is_fully_visible(window, qapp):
    elapsed = _open(window, qapp, "small")

    assert window.session_id == "small"
    assert len(window.conversation.history) == 6
    assert len(window.transcript.messages) == 6
    assert "问题 0" in window.transcript.messages[0].body.toPlainText()
    assert "回答 2" in window.transcript.messages[-1].body.toPlainText()
    assert elapsed < SWITCH_LIMIT_SECONDS


def test_large_history_opens_with_bounded_first_screen(window, qapp):
    elapsed = _open(window, qapp, "large")

    assert window.session_id == "large"
    assert len(window.conversation.history) == LARGE_TURNS * 2
    assert window.conversation.history[0].content.startswith("问题 0")
    assert window.conversation.history[-1].content.startswith("回答 149")
    assert 0 < len(window.transcript.messages) <= INITIAL_ROW_LIMIT
    assert "回答 149" in window.transcript.messages[-1].body.toPlainText()
    assert elapsed < SWITCH_LIMIT_SECONDS, (
        f"Opening {LARGE_TURNS} turns took {elapsed:.2f}s; the UI should render "
        "only a bounded recent slice before returning."
    )

    # The archive is still navigable; loading an older page extends the visible
    # range without replacing the complete model history.
    first_index = window.transcript.messages[0].history_index
    assert first_index is not None and first_index > 0
    page, last = window.transcript, window.transcript.messages[-1]
    assert not hasattr(page, 'more_button')
    _scroll_earlier(window, qapp)
    assert window.transcript.messages[0].history_index < first_index
    assert window.transcript is page and page.messages[-1] is last
    assert "回答 149" in window.transcript.messages[-1].body.toPlainText()
    assert len(window.conversation.history) == LARGE_TURNS * 2


def test_pages_eventually_reach_the_first_message(window, qapp):
    _open(window, qapp, "paged")
    previous_index = window.transcript.messages[0].history_index
    assert previous_index is not None and previous_index > 0

    for _ in range(10):
        if window.conversation_view._history_start == 0:
            break
        _scroll_earlier(window, qapp)
        current_index = window.transcript.messages[0].history_index
        assert current_index is not None and current_index < previous_index
        previous_index = current_index

    assert previous_index == 0
    assert window.transcript._earlier_count == 0
    assert len(window.transcript.messages) == len(window.conversation.history) == 110
    assert "回答 54" in window.transcript.messages[-1].body.toPlainText()


def test_thousand_turn_history_has_the_same_switch_budget(window, qapp):
    elapsed = _open(window, qapp, "thousand")

    assert window.session_id == "thousand"
    assert len(window.conversation.history) == 2_000
    assert 0 < len(window.transcript.messages) <= INITIAL_ROW_LIMIT
    assert "回答 999" in window.transcript.messages[-1].body.toPlainText()
    assert elapsed < SWITCH_LIMIT_SECONDS


def test_single_long_answer_uses_a_bounded_preview(window, qapp):
    elapsed = _open(window, qapp, "long-answer")

    assert window.session_id == "long-answer"
    assert len(window.conversation.history[-1].content) == LONG_CONTENT_SIZE
    visible_text = window.transcript.messages[-1].body.toPlainText()
    assert visible_text.startswith("答")
    assert len(visible_text) <= 13_000
    assert elapsed < SWITCH_LIMIT_SECONDS
    row = window.transcript.messages[-1]
    assert row.body_expand_button is not None
    assert row.copy_text() == window.conversation.history[-1].content
    row.expand_body()
    assert row.body.toPlainText() == window.conversation.history[-1].content


def test_single_long_user_message_previews_but_edits_full_text(window, qapp):
    elapsed = _open(window, qapp, "long-user")

    assert window.session_id == "long-user"
    full_text = window.conversation.history[0].content
    assert len(full_text) == LONG_CONTENT_SIZE
    row = window.transcript.messages[0]
    assert row.history_index == 0
    assert row.body.toPlainText().startswith("问")
    assert len(row.body.toPlainText()) <= 13_000
    assert row.copy_text() == full_text
    assert elapsed < SWITCH_LIMIT_SECONDS

    window._edit_message(row)
    assert window.input.toPlainText() == full_text
    window._cancel_message_edit()
    row.expand_body()
    assert row.body.toPlainText() == full_text


def test_single_long_tool_output_does_not_block_switch(window, qapp):
    elapsed = _open(window, qapp, "long-tool")

    assert window.session_id == "long-tool"
    assert len(window.conversation.history[2].tool_results[0].content) == LONG_CONTENT_SIZE
    activity = window.transcript.messages[-1].activity
    assert activity is not None
    assert "read-1" in activity.records
    assert len(activity.records["read-1"].content.toPlainText()) <= 30_100
    assert elapsed < SWITCH_LIMIT_SECONDS


def test_single_long_tool_input_is_deferred_until_expanded(window, qapp):
    elapsed = _open(window, qapp, "long-tool-input")

    assert window.session_id == "long-tool-input"
    assert len(window.conversation.history[1].tool_uses[0].input["command"]) == LONG_CONTENT_SIZE
    activity = window.transcript.messages[-1].activity
    assert activity is not None
    record = activity.records["input-1"]
    assert len(record.content.toPlainText()) < 100
    assert elapsed < SWITCH_LIMIT_SECONDS

    record.toggle.click()
    qapp.processEvents()
    assert record.content.toPlainText().startswith("$ xxx")
    assert len(record.content.toPlainText()) <= 30_100


def test_background_load_keeps_gui_responsive_and_discards_stale_result(
    window, qapp, monkeypatch
):
    """A slow archive must not block input or replace a newer selection."""
    entered, release, loaded = Event(), Event(), Event()
    original_load = desktop_conversations.load_session
    completion_threads = []
    main_thread = get_ident()

    def controlled_load(project, session_id):
        if session_id == "large":
            entered.set()
            release.wait(timeout=3)
            loaded.set()
        return original_load(project, session_id)

    view = window.conversation_view
    complete = view._complete_background_load

    def observe_completion(payload):
        completion_threads.append(get_ident())
        return complete(payload)

    monkeypatch.setattr(desktop_conversations, "load_session", controlled_load)
    monkeypatch.setattr(view, "_requires_background_load",
                        lambda _project, session_id: session_id == "large")
    monkeypatch.setattr(view, "_complete_background_load", observe_completion)

    item = next(
        window.sessions_box.item(index)
        for index in range(window.sessions_box.count())
        if window.sessions_box.item(index).data(Qt.ItemDataRole.UserRole) == "large"
    )
    ticks = []
    QTimer.singleShot(0, lambda: ticks.append(True))
    try:
        started = perf_counter()
        window._open_selected_session(item)
        click_elapsed = perf_counter() - started
        qapp.processEvents()
        assert click_elapsed < 0.5
        assert ticks, "The GUI event loop did not process a queued timer."
        assert entered.wait(timeout=1), "The archive loader did not enter its worker thread."

        _open(window, qapp, "small")
        assert window.session_id == "small"
        assert window.conversation.history[-1].content.startswith("回答 2")

        release.set()
        assert loaded.wait(timeout=2)
        deadline = monotonic() + 2
        while not completion_threads and monotonic() < deadline:
            qapp.processEvents()
            sleep(0.01)
        assert completion_threads, "The stale worker result was never delivered to the GUI."
        assert completion_threads == [main_thread]
        assert window.session_id == "small"
        assert len(window.conversation.history) == 6
        assert "回答 2" in window.transcript.messages[-1].body.toPlainText()
    finally:
        release.set()


def test_background_load_commits_latest_history_on_gui_thread(
    window, qapp, monkeypatch
):
    _open(window, qapp, "small")
    previous = window.conversation
    entered, release = Event(), Event()
    original_load = desktop_conversations.load_session
    completion_threads = []
    main_thread = get_ident()

    def controlled_load(project, session_id):
        if session_id == "large":
            entered.set()
            release.wait(timeout=3)
        return original_load(project, session_id)

    view = window.conversation_view
    complete = view._complete_background_load

    def observe_completion(payload):
        completion_threads.append(get_ident())
        return complete(payload)

    monkeypatch.setattr(desktop_conversations, "load_session", controlled_load)
    monkeypatch.setattr(view, "_requires_background_load",
                        lambda _project, session_id: session_id == "large")
    monkeypatch.setattr(view, "_complete_background_load", observe_completion)
    item = next(
        window.sessions_box.item(index)
        for index in range(window.sessions_box.count())
        if window.sessions_box.item(index).data(Qt.ItemDataRole.UserRole) == "large"
    )

    try:
        started = perf_counter()
        window._open_selected_session(item)
        assert perf_counter() - started < 0.5
        qapp.processEvents()
        assert entered.wait(timeout=1)
        assert window.session_id == "small"
        assert window.conversation is previous
        assert len(window.transcript.messages) == 6

        release.set()
        deadline = monotonic() + 2
        while window.session_id != "large" and monotonic() < deadline:
            qapp.processEvents()
            sleep(0.01)
        assert window.session_id == "large"
        assert completion_threads == [main_thread]
        assert len(window.conversation.history) == LARGE_TURNS * 2
        assert 0 < len(window.transcript.messages) <= INITIAL_ROW_LIMIT
        assert "回答 149" in window.transcript.messages[-1].body.toPlainText()
    finally:
        release.set()


def test_closing_window_invalidates_pending_background_load(window, qapp, monkeypatch):
    _open(window, qapp, "small")
    entered, release, loaded = Event(), Event(), Event()
    original_load = desktop_conversations.load_session

    def controlled_load(project, session_id):
        if session_id == "large":
            entered.set()
            release.wait(timeout=3)
            loaded.set()
        return original_load(project, session_id)

    view = window.conversation_view
    monkeypatch.setattr(desktop_conversations, "load_session", controlled_load)
    monkeypatch.setattr(view, "_requires_background_load",
                        lambda _project, session_id: session_id == "large")
    item = next(
        window.sessions_box.item(index)
        for index in range(window.sessions_box.count())
        if window.sessions_box.item(index).data(Qt.ItemDataRole.UserRole) == "large"
    )

    try:
        window._open_selected_session(item)
        assert entered.wait(timeout=1)
        window.close()
        release.set()
        assert loaded.wait(timeout=2)
        deadline = monotonic() + 0.25
        while monotonic() < deadline:
            qapp.processEvents()
            sleep(0.01)
        assert window.session_id == "small"
        assert len(window.conversation.history) == 6
    finally:
        release.set()


def _remember_project_session(window, session_id):
    window._settings.setValue(window._project_session_key(window.project), session_id)
    window.project_registry.views.clear()


def test_restoring_a_projects_last_session_uses_the_bounded_first_screen(window, qapp):
    """Switching to a project restores its conversation like the sidebar does."""
    _open(window, qapp, "small")
    _remember_project_session(window, "large")

    started = perf_counter()
    window._restore_project_view()
    qapp.processEvents()

    assert window.session_id == "large"
    assert len(window.conversation.history) == LARGE_TURNS * 2
    assert 0 < len(window.transcript.messages) <= INITIAL_ROW_LIMIT
    assert "回答 149" in window.transcript.messages[-1].body.toPlainText()
    assert perf_counter() - started < SWITCH_LIMIT_SECONDS


def test_restoring_a_project_with_a_huge_archive_stays_off_the_gui_thread(
    window, qapp, monkeypatch
):
    """A project restore must not freeze the window while its archive parses."""
    _open(window, qapp, "small")
    _remember_project_session(window, "large")
    entered, release = Event(), Event()
    original_load = desktop_conversations.load_session
    view = window.conversation_view

    def controlled_load(project, session_id):
        if session_id == "large":
            entered.set()
            release.wait(timeout=3)
        return original_load(project, session_id)

    monkeypatch.setattr(desktop_conversations, "load_session", controlled_load)
    monkeypatch.setattr(view, "_requires_background_load",
                        lambda _project, session_id: session_id == "large")
    try:
        started = perf_counter()
        window._restore_project_view()
        assert perf_counter() - started < 0.5
        qapp.processEvents()
        assert entered.wait(timeout=1), "The archive loader did not enter its worker thread."
        assert window.session_id == "small"
        assert len(window.transcript.messages) == 6

        release.set()
        deadline = monotonic() + 2
        while window.session_id != "large" and monotonic() < deadline:
            qapp.processEvents()
            sleep(0.01)
        assert window.session_id == "large"
        assert len(window.conversation.history) == LARGE_TURNS * 2
        assert 0 < len(window.transcript.messages) <= INITIAL_ROW_LIMIT
        assert "回答 149" in window.transcript.messages[-1].body.toPlainText()
    finally:
        release.set()


def test_the_background_gate_catches_a_heavy_page_in_a_small_archive(window, qapp):
    """按体积判定的老阈值会放过它：归档不到 200 KB，但最新一页的落屏成本已超预算。

    这正是过去真正卡住切换的那一类——一页要渲染的工作量已经超标，而档案按大小
    看还差得远（本例比旧的 8 MiB 阈值小两个数量级）。
    """
    view = window.conversation_view
    project = str(window.project)
    archive = window.project / ".codepulse" / "sessions" / "desktop" / "heavy-tool-calls" / "conversation.jsonl"
    assert archive.stat().st_size < 8 * 1024 * 1024  # 老阈值会放它同步走
    assert view._requires_background_load(project, "heavy-tool-calls") is True


def test_the_background_gate_sees_both_of_its_terms(window, qapp, monkeypatch):
    """判定同时看解析量（体积）与落屏量（首屏工作量）：两头各自接通，两头都轻时不拦。

    `heavy-tool-calls` 证明"落屏"这一端真的接着线（体积小照样拦）；这里把体积
    阈值压到 1 字节，证明"解析"这一端也接着线。两条都接上，才是完整的判定。
    """
    view = window.conversation_view
    project = str(window.project)
    # thousand 的首页远低于一页预算：体积再大，也不该为"渲染"起线程。
    work = desktop_conversations.sessions.first_screen_work(
        project, "thousand", records=INITIAL_ROW_LIMIT
    )
    assert work < desktop_conversations.SYNC_RENDER_BUDGET
    # 解析那一端：越过体积阈值即判后台（阈值压到 1 字节即可观测接线，
    # 不必真造一个 4 MiB 的夹具拖慢整个文件）。
    monkeypatch.setattr(desktop_conversations, "SYNC_LOAD_BYTES", 1)
    assert view._requires_background_load(project, "thousand") is True
    assert view._requires_background_load(project, "heavy-tool-calls") is True
    # 两头都恢复后，小会话必须继续同步：别为一个 6 条的会话白起线程、闪状态行。
    monkeypatch.setattr(desktop_conversations, "SYNC_LOAD_BYTES", 8 * 1024 * 1024)
    assert view._requires_background_load(project, "small") is False


def test_large_session_arrives_with_its_token_total_warmed(window, qapp):
    """冷切换的第三次开销：token 总量必须在加载线程里算完。

    以前 `ContextRing.refresh()` 会在 GUI 线程上首次调用 `estimate_tokens()`，
    对几千条记录（含中文工具输出）要扫几百毫秒到数秒——这就是"第一次切到
    上下文多的会话会卡一下"。现在总量随档案一起在后台线程预热，切换只需读缓存。
    """
    _open(window, qapp, "large")
    conversation = window.conversation
    assert len(conversation.history) == LARGE_TURNS * 2
    assert conversation._units_count == len(conversation.history), (
        "档案加载完成后缓存就该是热的，而不是留给 GUI 线程第一次读环时再扫"
    )
    started = perf_counter()
    total = conversation.estimate_tokens()
    assert total > 0 and perf_counter() - started < 0.02


def test_cross_project_session_open_avoids_duplicate_project_and_skill_setup(window, qapp, monkeypatch, tmp_path):
    """跨项目打开目标会话时不该白建空会话并把项目列表与技能目录连扫两遍。"""
    other = tmp_path / "other_project"
    other.mkdir()
    conv = Conversation()
    conv.add_user("你好")
    conv.add_assistant("在。")
    save_session(str(other), "cross-1", conv, title="跨项目会话")

    calls = {"new_chat": 0, "refresh_projects": 0, "setup_skills": 0}
    orig_new_chat = window.new_chat
    orig_refresh_projects = window._refresh_projects
    orig_setup_skills = window._setup_skills

    monkeypatch.setattr(window, "new_chat", lambda *a, **kw: (calls.__setitem__("new_chat", calls["new_chat"] + 1), orig_new_chat(*a, **kw))[1])
    monkeypatch.setattr(window, "_refresh_projects", lambda *a, **kw: (calls.__setitem__("refresh_projects", calls["refresh_projects"] + 1), orig_refresh_projects(*a, **kw))[1])
    monkeypatch.setattr(window, "_setup_skills", lambda *a, **kw: (calls.__setitem__("setup_skills", calls["setup_skills"] + 1), orig_setup_skills(*a, **kw))[1])

    window.conversation_view._request_session_open(other, "cross-1", title="跨项目会话", from_sidebar=True)
    qapp.processEvents()

    assert window.project == other.resolve()
    assert window.session_id == "cross-1"
    assert calls["new_chat"] == 0
    assert calls["refresh_projects"] == 0
    assert calls["setup_skills"] == 1


def test_warm_back_and_forth_switch_skips_session_rescan_and_history_recomputation(
    window, qapp, monkeypatch
):
    """来回切换已在侧栏列出的长会话时，不得重扫全部项目会话列表、全部历史产物或系统环境。"""
    from codepulse import artifacts
    from codepulse.desktop.shell import desktop_panels
    from codepulse.prompt import environment

    _open(window, qapp, "large")
    _open(window, qapp, "paged")
    window._refresh_sessions()

    refresh_calls = []
    orig_refresh = window._refresh_sessions
    monkeypatch.setattr(window, "_refresh_sessions", lambda *a, **kw: (refresh_calls.append(True), orig_refresh(*a, **kw))[1])

    artifact_calls = []
    orig_artifacts = artifacts.history_artifacts
    monkeypatch.setattr(artifacts, "history_artifacts", lambda *a, **kw: (artifact_calls.append(True), orig_artifacts(*a, **kw))[1])

    window.overview_store.refresh(force=True)
    artifact_calls.clear()

    # 预热两个会话的开销估算缓存，再验证来回切换时不重复探测 Shell PATH。
    desktop_panels._estimate_overhead_parts(window, window.conversation, include_history_tools=True)
    _open(window, qapp, "large")
    desktop_panels._estimate_overhead_parts(window, window.conversation, include_history_tools=True)

    which_calls = []
    orig_which = environment.shutil.which
    monkeypatch.setattr(environment.shutil, "which", lambda name: (which_calls.append(name), orig_which(name))[1])

    for target in ("paged", "large", "paged", "large"):
        _open(window, qapp, target)
        desktop_panels._estimate_overhead_parts(window, window.conversation, include_history_tools=True)

    assert refresh_calls == []
    assert artifact_calls == []
    assert which_calls == []


def test_session_page_cache_ignores_checkpoint_weight_on_save(window, qapp):
    """大型 checkpoints 索引不该把缓存页的体积乘三算爆，导致长会话切走即被淘汰。"""
    _open(window, qapp, "large")
    large_key = desktop_conversations.session_key(window.project, "large")
    fake_history = SimpleNamespace(directory=window.project)
    window.conversation_view.remember_current_state()
    state = window.conversation_view.session_states[large_key]
    state.checkpoint = (lambda: fake_history, (1, 1, 60 * 1024 * 1024))

    _open(window, qapp, "paged")
    cached = window.conversation_view.session_cache.pages.get(large_key)
    assert cached is not None
    assert cached.cost < window.conversation_view.session_cache.max_bytes


def test_background_load_survives_active_turn_completion_and_cleans_stale_failure(
    window, qapp, monkeypatch
):
    """1) 活跃会话流式结束导致 history 变长时，不误杀切向另一会话的后台加载；
    2) 打开会话时不弹「正在打开会话…」无用提示，真正因会话上下文变化而丢弃时回调 on_failure。"""
    _open(window, qapp, "small")
    entered, release = Event(), Event()
    original_load = desktop_conversations.load_session

    def controlled_load(project, session_id):
        if session_id == "large":
            entered.set()
            release.wait(timeout=3)
        return original_load(project, session_id)

    view = window.conversation_view
    monkeypatch.setattr(desktop_conversations, "load_session", controlled_load)
    monkeypatch.setattr(view, "_requires_background_load",
                        lambda _project, session_id: session_id == "large")

    # 1) Simulate active turn in 'small' finishing while 'large' loads in background.
    window.busy = True
    opened_calls = []
    failed_calls = []
    try:
        accepted = view._request_session_open(
            window.project, "large", title="large", from_sidebar=True,
            announce=True, on_opened=lambda: opened_calls.append(True),
            on_failure=failed_calls.append,
        )
        assert accepted is True
        assert entered.wait(timeout=1)
        assert window.status.text() != "正在打开会话…"

        window.conversation.add_assistant("当前会话这一轮回复结束")
        window.busy = False

        release.set()
        deadline = monotonic() + 2
        while window.session_id != "large" and monotonic() < deadline:
            qapp.processEvents()
            sleep(0.01)
        assert window.session_id == "large"
        assert opened_calls == [True]
        assert failed_calls == []
        assert window.status.text() != "正在打开会话…"
    finally:
        release.set()
        window.busy = False

    # 2) Genuine user activity while background load is in flight -> discards cleanly
    # and invokes on_failure without flashing a loading toast.
    _open(window, qapp, "small")
    view.session_cache.take(window.project, "large")
    entered.clear()
    release.clear()
    stale_opened = []
    stale_failed = []
    try:
        view._request_session_open(
            window.project, "large", title="large", from_sidebar=True,
            announce=True, on_opened=lambda: stale_opened.append(True),
            on_failure=stale_failed.append,
        )
        assert entered.wait(timeout=1)
        assert window.status.text() != "正在打开会话…"
        view.note_user_activity()

        release.set()
        deadline = monotonic() + 2
        while not stale_failed and monotonic() < deadline:
            qapp.processEvents()
            sleep(0.01)
        assert window.session_id == "small"
        assert stale_opened == []
        assert len(stale_failed) == 1
        assert window.status.text() != "正在打开会话…"
    finally:
        release.set()

    # 3) Same cleanup when staged restore becomes stale mid-slicing.
    _open(window, qapp, "small")
    view.session_cache.take(window.project, "large")
    entered.clear()
    release.set()
    staged_failed = []
    view._request_session_open(
        window.project, "large", title="large", from_sidebar=True,
        announce=True, on_failure=staged_failed.append,
    )
    deadline = monotonic() + 2
    while view._staged_restore is None and monotonic() < deadline:
        qapp.processEvents()
        sleep(0.01)
    assert view._staged_restore is not None
    assert window.status.text() != "正在打开会话…"
    view.note_user_activity()
    deadline = monotonic() + 2
    while not staged_failed and monotonic() < deadline:
        qapp.processEvents()
        sleep(0.01)
    assert window.session_id == "small"
    assert view._staged_restore is None
    assert len(staged_failed) == 1
    assert window.status.text() != "正在打开会话…"

