"""Interaction checks for task navigation, live status and scoped cancellation."""
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse.desktop.shell import desktop_task_center as center
from codepulse.tool.static_preview import previews
from test_desktop_background_runs import agents, begin, pump, qapp, window  # noqa: F401
from test_desktop_background_tasks import hub, start_task  # noqa: F401


def test_two_live_sessions_stop_only_selected_turn(window, agents, monkeypatch):
    first, _, _ = begin(window, agents, "会话甲")
    window.sidebar_navigation.new_chat()
    second, _, _ = begin(window, agents, "会话乙")
    window._open_runtime()
    page = window._runtime_page
    page._tab_buttons["sessions"].click()
    QApplication.processEvents()
    assert {t.session for t in center.active_tasks(window)} == {first, second}
    assert window.left_rail.runtime_button._badge_count == 2
    assert page._tab_buttons["sessions"].text().endswith(" 2")
    rows = [r for r in page.findChildren(center.TaskRow) if r.isVisible()]
    assert len(rows) == 2
    first_row = next(r for r in rows if r.task.session == first)
    QTest.mouseMove(first_row, first_row.rect().center())
    pump(window, lambda: first_row.action.isVisible(), timeout=1)
    assert first_row.action.isVisible()
    assert all(not r.action.isVisible() for r in rows if r is not first_row)
    monkeypatch.setattr(window, "_confirm", lambda *_: False)
    QTest.mouseClick(first_row.action, Qt.MouseButton.LeftButton)
    assert not agents.cancelled
    monkeypatch.setattr(window, "_confirm", lambda *_: True)
    QTest.mouseClick(first_row.action, Qt.MouseButton.LeftButton)
    pump(window, lambda: not window.session_runs.find(window.project, first).running)
    assert agents.cancelled == {"会话甲"}
    assert window.session_id == second and window.busy
    agents.releases["会话乙"].set()
    pump(window, lambda: not window.busy)
    page._on_tick()
    assert not center.active_tasks(window)
    assert len(window.session_runs.recent_completed) == 1
    assert window.session_runs.recent_completed[0][1] == second
    assert window.left_rail.runtime_button.badge_tone() is None


def test_background_process_and_preview_are_scoped(window, hub, monkeypatch):
    start_task(hub, window, description="保留的后台任务")
    entry = window.project / "index.html"
    entry.write_text("<p>test</p>", encoding="utf-8")
    scope = (window.project, "test-preview")
    result = previews.start(entry, scope=scope)
    try:
        window._open_runtime()
        page = window._runtime_page
        page._tab_buttons["commands"].click()
        QApplication.processEvents()
        row = page.command_rows[0]
        QTest.mouseClick(row, Qt.MouseButton.LeftButton)
        assert row.output.isVisible()
        QTest.keyClick(row, Qt.Key.Key_Return)
        assert not row.output.isVisible()
        page._tab_buttons["previews"].click()
        tasks = center.active_tasks(window)
        assert {t.kind for t in tasks} == {"commands", "previews"}
        preview = next(t for t in tasks if t.kind == "previews")
        assert preview.detail == result["url"]
        page._mode_btn.click()
        page._tab_buttons["processes"].click()
        assert page._tab_buttons["processes"].text() == "进程 2"
        page._mode_btn.click()
        assert page._tab == "previews"
        monkeypatch.setattr(window, "_confirm", lambda *_: True)
        center._stop(page, preview)
        pump(window, lambda: not previews.url_of(preview.terminal))
        assert [t.kind for t in center.active_tasks(window)] == ["commands"]
    finally:
        previews.close_scope(*scope)


def test_notification_filter_and_reopen_resize_without_changing_page(window, monkeypatch):
    from codepulse.desktop.shell import desktop_inbox as inbox

    items = [inbox.InboxItem(str(i), kind, "标题" * 50, "测试", "项目", 1)
             for i, kind in enumerate(("waiting", "done", "error"))]
    monkeypatch.setattr(inbox, "collect_inbox_items", lambda w: items)
    window.input.setPlainText("保留草稿")
    window._open_inbox()
    QTest.qWait(40)
    popup = window._inbox_page
    initial = popup.height()
    popup._filter_toggle.click()
    popup._filter_buttons["waiting"].click()
    QTest.qWait(40)
    assert popup.height() < initial
    assert popup._scroll.height() >= popup._list_layout.sizeHint().height()
    assert popup._scroll.horizontalScrollBar().maximum() == 0
    assert [r.item.kind for r in popup.findChildren(inbox._InboxRow) if r.isVisible()] == ["waiting"]
    window._open_inbox()
    assert not popup.isVisible()
    window._open_inbox()
    QTest.qWait(40)
    assert popup.height() >= initial
    assert popup._scroll.verticalScrollBar().maximum() == 0
    assert window.main_stack.currentWidget() is window.chat_panel
    assert window.input.toPlainText() == "保留草稿"
    popup.hide()


def test_notification_title_and_read_action_are_independent(window, monkeypatch):
    from codepulse.desktop.shell import desktop_inbox as inbox

    items = [inbox.InboxItem(sid, "done", sid, "已完成", "项目", 1, session_id=sid,
                             project=window.project) for sid in ("first", "second")]
    window._inbox_dismissed_keys = set()
    monkeypatch.setattr(inbox, "collect_inbox_items", lambda w: [
        it for it in items if it.key not in w._inbox_dismissed_keys])
    opened = []

    def navigate(project, session_id, **kwargs):
        opened.append((project, session_id))
        kwargs["on_opened"]()

    monkeypatch.setattr(window.conversation_view, "_request_session_open", navigate)
    window._open_inbox()
    popup = window._inbox_page
    QTest.qWait(40)
    row = next(r for r in popup.findChildren(inbox._InboxRow) if r.item.key == "first")
    QTest.mouseMove(row, row.rect().center())
    pump(window, lambda: row.action.isVisible(), timeout=1)
    assert row.action.isVisible()
    QTest.mouseClick(row.action, Qt.MouseButton.LeftButton)
    QTest.qWait(40)
    assert popup.isVisible() and not opened
    assert window._inbox_dismissed_keys == {"first"}
    row = next(r for r in popup.findChildren(inbox._InboxRow) if r.isVisible())
    QTest.mouseClick(row.labels.itemAt(0).widget(), Qt.MouseButton.LeftButton)
    assert not popup.isVisible()
    assert opened == [(window.project, "second")]
    assert window._inbox_dismissed_keys == {"first", "second"}

def test_empty_task_view_has_a_working_new_task_action(window, monkeypatch):
    from PySide6.QtWidgets import QPushButton

    monkeypatch.setattr(center, "active_tasks", lambda _w: [])
    clicked = []
    monkeypatch.setattr(window.sidebar_navigation, "new_chat", lambda: clicked.append(True))
    window._open_runtime()
    page = window._runtime_page
    QApplication.processEvents()
    assert page.findChild(center.ActivityArtwork).isVisible()
    button = next(b for b in page.findChildren(QPushButton) if b.accessibleName() == "新建任务")
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    assert clicked == [True]
    page._tab_buttons["previews"].click()
    assert not button.isVisible()


def test_short_history_is_visible_and_can_be_collapsed(window, monkeypatch):
    from codepulse.desktop.shell.desktop_usage_kit import UsagePillButton

    live = center.Task("sessions", "正在执行", "正在生成回复", None, session="current")
    monkeypatch.setattr(center, "active_tasks", lambda _w: [live])
    window.session_runs.recent_completed.append((window.project, "done", "已完成", 1000))
    window._open_runtime()
    page = window._runtime_page
    QApplication.processEvents()
    completed = next(r for r in page.findChildren(center.TaskRow) if r.task.finished)
    assert completed.isVisible()
    toggle = next(b for b in page.findChildren(UsagePillButton) if b.text() == "收起")
    toggle.click()
    assert not completed.isVisible()
    page.refresh()
    QApplication.processEvents()
    assert not any(r.isVisible() and r.task.finished for r in page.findChildren(center.TaskRow))


def test_inbox_blocked_and_running_error_outcomes_are_classified_accurately(window):
    from types import SimpleNamespace
    from codepulse.desktop.shell import desktop_inbox as inbox

    ctrl_blocked = SimpleNamespace(session_id="s-blocked", project=window.project, identity=None)
    ctrl_running = SimpleNamespace(session_id="s-running", project=window.project, identity=None)
    run_blocked = SimpleNamespace(
        controller=ctrl_blocked, title="受阻任务", running=False, waiting=False,
        had_error=False, was_cancelled=False, needs_input=False, blocked=True, partial=False,
        finished_at=1.0,
    )
    run_running_partial = SimpleNamespace(
        controller=ctrl_running, title="进行中任务", running=True, waiting=False,
        had_error=False, was_cancelled=False, needs_input=False, blocked=False, partial=True,
        finished_at=None,
    )
    window.session_runs.runs[("blocked",)] = run_blocked
    window.session_runs.runs[("running",)] = run_running_partial
    try:
        items = {it.session_id: it for it in inbox.collect_inbox_items(window)}
        assert "s-running" not in items
        assert items["s-blocked"].kind == "error"
        assert "受阻" in items["s-blocked"].subtitle
    finally:
        window.session_runs.runs.pop(("blocked",), None)
        window.session_runs.runs.pop(("running",), None)


def test_inbox_clicking_automation_when_already_on_automation_keeps_page_open(window, tmp_path, monkeypatch):
    from codepulse.automation.store import Store
    from codepulse.desktop.shell import desktop_inbox as inbox

    auto_dir = tmp_path / "automation"
    store = Store(auto_dir)
    resolved = str(window.project.resolve())
    store.put("t-open", resolved, {"name": "巡检", "kind": "agent", "prompt": "check"}, state="active")
    run_id = store.begin({"id": "t-open", "project": resolved, "spec": {"name": "巡检"}})
    store.finish(run_id, "completed", "ok")
    monkeypatch.setattr(inbox, "automation_home", lambda: auto_dir)

    window._open_automation()
    QApplication.processEvents()
    assert window._automation_active is True
    assert window.main_stack.currentWidget() is window._automation_page

    window._open_inbox()
    QApplication.processEvents()
    item = next(it for it in inbox.collect_inbox_items(window) if it.task_id == "t-open")
    window._inbox_page._open_item(item)
    QApplication.processEvents()
    assert window._automation_active is True
    assert window.main_stack.currentWidget() is window._automation_page
    assert inbox.unseen_automation_runs(None, limit=10) == []


def test_released_needs_input_run_clears_when_opened_from_disk(window):
    from types import SimpleNamespace
    from codepulse.conversation import Conversation
    from codepulse.desktop.chat.desktop_session_cache import session_key
    from codepulse.desktop.shell import desktop_inbox as inbox
    from codepulse.sessions import save_session

    conv = Conversation()
    conv.add_user("请帮我确认方案")
    conv.add_assistant("请选择方案 A 或 B")
    save_session(str(window.project), "released-q", conv)
    key = session_key(window.project, "released-q")
    stale_run = SimpleNamespace(
        controller=SimpleNamespace(
            session_id="released-q", project=window.project, identity=None,
            conversation=SimpleNamespace(history=()), close=lambda: None,
        ),
        title="请帮我确认方案", running=False, waiting=False, had_error=False, was_cancelled=False,
        needs_input=True, blocked=False, partial=False, released=True, page=None, finished_at=1.0,
    )
    window.session_runs.runs[key] = stale_run
    try:
        assert any(it.session_id == "released-q" and it.kind == "waiting" for it in inbox.collect_inbox_items(window))
        assert any(t.session == "released-q" and t.waiting for t in center.active_tasks(window))
        window.conversation_view._request_session_open(
            window.project, "released-q", title="请帮我确认方案", from_sidebar=True, interactive=False,
        )
        QApplication.processEvents()
        assert key not in window.session_runs.runs
        assert not any(it.session_id == "released-q" for it in inbox.collect_inbox_items(window))
        assert not any(t.session == "released-q" for t in center.active_tasks(window))
    finally:
        window.session_runs.runs.pop(key, None)


def test_recent_completed_deduplicates_hides_active_and_prunes_deleted(window, monkeypatch):
    from types import SimpleNamespace

    run = SimpleNamespace(controller=SimpleNamespace(project=window.project, session_id="s-dup"), title="第一次")
    window.session_runs._record_completed(run)
    run.title = "第二次"
    window.session_runs._record_completed(run)
    assert len(window.session_runs.recent_completed) == 1
    assert window.session_runs.recent_completed[0][2] == "第二次"

    # Active session must not also appear in "最近完成"
    live = center.Task("sessions", "第二次", "正在执行", None, project=window.project, session="s-dup")
    monkeypatch.setattr(center, "active_tasks", lambda _w: [live])
    window._open_runtime()
    page = window._runtime_page
    page.refresh()
    QApplication.processEvents()
    assert not any(r.task.finished and r.task.session == "s-dup" for r in page.findChildren(center.TaskRow))

    # Forgetting session indices prunes deleted sessions from recent_completed
    window.conversation_view._forget_session_indices(window.project, "s-dup")
    assert list(window.session_runs.recent_completed) == []


def test_expanded_command_output_populates_immediately_on_refresh(window, hub):
    view = start_task(
        hub,
        window,
        description="带输出后台命令",
        source='import time; print("HELLO_BG_OUTPUT", flush=True); time.sleep(30)',
    )
    tid = view.terminal_id
    pump(window, lambda: (hub.get(tid) is not None and hub.get(tid).output_bytes > 0), timeout=3)
    window._open_runtime()
    page = window._runtime_page
    page._tab_buttons["commands"].click()
    page.expanded_commands.add(tid)
    page.refresh()
    row = next(r for r in page.command_rows if r.task.terminal == tid)
    assert not row.output.isHidden()
    assert "HELLO_BG_OUTPUT" in row.output.toPlainText()


def test_inbox_skipped_filter_and_pagination_reset_on_reopen(window, monkeypatch):
    from codepulse.desktop.shell import desktop_inbox as inbox

    items = [inbox.InboxItem("auto:s1", "skipped", "跳过任务", "已跳过", "项目", 1, is_automation=True)]
    monkeypatch.setattr(inbox, "collect_inbox_items", lambda _w: items)
    window._open_inbox()
    popup = window._inbox_page
    QApplication.processEvents()
    popup._visible_count = 90
    popup._set_filter("done")
    QApplication.processEvents()
    assert not any(r.isVisible() for r in popup.findChildren(inbox._InboxRow))
    popup._set_filter("skipped")
    QApplication.processEvents()
    assert [r.item.key for r in popup.findChildren(inbox._InboxRow) if r.isVisible()] == ["auto:s1"]
    popup.hide()
    window._open_inbox()
    QApplication.processEvents()
    assert popup._visible_count == popup._page_size
    popup.hide()
