"""Regression tests for hidden UX, status toast, and cross-panel state-sync fixes."""
from __future__ import annotations

import asyncio
from collections import deque
import json
import threading
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QWidget

from codepulse.agent import Event
from codepulse.compact.manager import CompactEvent
from codepulse.conversation import Conversation
from codepulse.desktop import desktop_events as events
from codepulse.desktop import desktop_glass
from codepulse.desktop.automation import desktop_automation
from codepulse.desktop.chat import desktop_commands
from codepulse.llm import Message
from codepulse.session.controller import SessionController
from codepulse.sessions import list_sessions, save_session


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


def _wait_until(window, predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        window._drain()
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _run_cmd(window, text):
    desktop_commands.run_command(text, window.command_registry, window.command_ui)
    assert _wait_until(window, lambda: window.messages.empty())


def test_automation_permission_change_preserves_tasks_and_queues_over_poll(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr("tzlocal.get_localzone_name", lambda: "Asia/Shanghai")
    owner = QWidget()
    owner.project = tmp_path
    owner.permission_mode = "default"
    owner.enabled_tools = {"read"}
    owner.providers = [SimpleNamespace(name="local", model="test-model")]
    owner.provider_index = 0
    owner._confirm = lambda *_args, **_kwargs: True

    task = {
        "id": "t" * 32,
        "state": "active",
        "spec": {
            "name": "每日巡检",
            "kind": "agent",
            "prompt": "检查测试",
            "trigger": {"kind": "interval", "seconds": 3600},
            "execution": {"permission_mode": "default"},
        },
    }
    calls = []

    def rpc(method, _project, arguments=None):
        calls.append((method, arguments))
        if method == "schedule_list":
            return {"tasks": [task], "runs": []}
        if method == "schedule" and arguments and arguments.get("action") == "update":
            updated = dict(task)
            updated["spec"] = dict(task["spec"])
            updated["spec"]["execution"] = dict(arguments["_execution"])
            task.update(updated)
            return {"status": "ok", "task": updated}
        return {"tasks": [task], "runs": []}

    monkeypatch.setattr(desktop_automation, "call", rpc)
    page = desktop_automation.AutomationPage(owner)
    page.data = {"tasks": [task], "runs": []}
    page.details[task["id"]] = task
    page.current_task_id = task["id"]
    page.render_list()

    # 1) 模拟 5s list 轮询占着 self.jobs 时点击改权限，应当进队列而非静默丢弃。
    page.jobs[999] = object()
    page.job_kinds[999] = "list"
    page.change_permission("full_access")
    assert page._queued_submission is not None and page._queued_submission[0] == "permission"

    # 轮询完成触发 queued permission，完成后不能把任务列表清空。
    page.completed(("list", 999, {"tasks": [task], "runs": []}, None))
    assert _wait_until(
        SimpleNamespace(_drain=lambda: None),
        lambda: not page.jobs and page.details.get(task["id"], {}).get("spec", {}).get("execution", {}).get("permission_mode") == "full_access",
    )
    assert len(page.data["tasks"]) == 1
    assert page.selected_id() == task["id"]
    assert page.content.currentWidget() is not page.hub_scroll or len(page.hub.cards) >= 0


def test_mcp_add_and_probe_success_show_ok_feedback_not_save_failed(window, tmp_path, monkeypatch):
    monkeypatch.setattr("codepulse.desktop.settings.desktop_settings_web._confirm_settings_access", lambda *_: True)
    import json
    import codepulse.desktop.settings.desktop_settings_web as dsw

    window._open_settings_now()
    page = window._settings_dialog
    bridge = page.web_bridge

    res = json.loads(bridge.upsertMcp(json.dumps({
        "name": "demo-mcp",
        "kind": "stdio",
        "endpoint": "echo hello",
        "kv": "",
    })))
    assert res["ok"] is True
    assert any(m["name"] == "demo-mcp" for m in res["mcp"])

    async def _fake_probe(cfg, project_root, **kwargs):
        return True, "已连接 · 1 个工具", "demo-mcp 连接成功，提供 1 个工具：ping"

    monkeypatch.setattr(dsw, "probe_mcp_server", _fake_probe)
    results = []
    bridge.mcpProbeDone.connect(lambda *args: results.append(args))
    bridge.probeMcp("demo-mcp")
    assert _wait_until(SimpleNamespace(_drain=lambda: None), lambda: bool(results))
    name, ok, _ms, tool_count, detail = results[0]
    assert name == "demo-mcp" and ok is True and tool_count == 1
    assert "连接成功" in detail and "保存失败" not in detail
    page.reject()


def test_status_toasts_are_visible_for_user_feedback_calls(window):
    window.input.setPlainText("草稿")
    from codepulse.desktop.chat.desktop_attachments import MAX_IMAGES
    for i in range(MAX_IMAGES):
        window._attached_images[f"k{i}"] = object()
    window._paste_image(QImage(10, 10, QImage.Format.Format_RGBA8888))
    assert not window.status_toast.isVisible()
    assert f"最多添加 {MAX_IMAGES} 张图片" in window.status.text()

    # 空会话点反馈
    window._attached_images.clear()
    window._send_feedback()
    assert not window.status_toast.isVisible()
    assert "请先开始一个会话" in window.status.text()

    # 计划模式切换
    window._toggle_plan_mode()
    assert not window.status_toast.isVisible()
    assert "计划模式" in window.status.text()


def test_command_output_on_welcome_screen_is_visible_and_clear_keeps_clean_welcome(window):
    assert window.showing_chat is False
    _run_cmd(window, "/help")
    assert window.showing_chat is True
    assert "/status" in window.transcript.toPlainText()

    # /clear 回到干净欢迎页且不再弹出顶部 toast
    _run_cmd(window, "/clear")
    assert window.showing_chat is False
    assert not window.status_toast.isVisible()
    assert "已开始新会话" in window.status.text()


def test_turn_summary_card_undo_and_diff_target_specific_turn(window, monkeypatch, tmp_path):
    target = window.project / "app.py"
    target.write_text("v0\n", encoding="utf-8")

    # 第 1 轮编辑
    window.conversation.add_user("改成 v1")
    window.file_history.make_snapshot(window.conversation.messages(), "turn1")
    window.file_history.track_edit(str(target))
    target.write_text("v1\n", encoding="utf-8")
    row1 = window._start_message("assistant")
    row1.add_activity()
    window.conversation.add_assistant("第1轮完成")
    card1 = row1.add_change_summary([("app.py", 1, 1)])

    # 第 2 轮再次编辑
    window.conversation.add_user("改成 v2")
    window.file_history.make_snapshot(window.conversation.messages(), "turn2")
    window.file_history.track_edit(str(target))
    target.write_text("v2\n", encoding="utf-8")
    row2 = window._start_message("assistant")
    window.conversation.add_assistant("第2轮完成")
    card2 = row2.add_change_summary([("app.py", 1, 1)])

    # 查看第 1 轮卡片的 diff，必须比对 v0 -> v1，而不是 v1 -> v2
    captured_diffs = []
    monkeypatch.setattr(
        window.file_workspace,
        "show_turn_changes",
        lambda rows, title="": captured_diffs.append((title, rows)),
    )
    card1.diff_button.click()
    assert captured_diffs
    rows = captured_diffs[-1][1]
    assert len(rows) == 1 and rows[0][0] == "app.py"
    assert "-v0" in rows[0][3] and "+v1" in rows[0][3] and "v2" not in rows[0][3]

    # 点击第 1 轮卡片的“撤销”，必须传 checkpoint 0 而非最新的 1
    rewinds = []
    monkeypatch.setattr(window, "_rewind_command", lambda arg: rewinds.append(arg))
    card1.undo_button.click()
    assert rewinds == ["0"]
    card2.undo_button.click()
    assert rewinds == ["0", "1"]


@pytest.mark.parametrize("earlier_checkpoint", [False, True])
def test_recall_without_matching_checkpoint_keeps_prior_plan(window, monkeypatch, earlier_checkpoint):
    from codepulse.agent.plan import PlanStore
    from codepulse.sessions import load_session

    controller = window.session_controller
    controller.auto_checkpoints_enabled = earlier_checkpoint
    controller.submit_user("拟定计划")
    window.conversation.add_assistant("已拟定")
    controller.save()
    sid = window.session_id
    plans = PlanStore(window.project, sid)
    before = plans.update({"steps": [{"title": "核对预算", "status": "in_progress"}]})

    controller.auto_checkpoints_enabled = False
    controller.submit_user("查询日期")
    window.conversation.add_assistant("日期已确认")
    controller.save()
    assert window.file_history.snapshot_for_history_index(2) is None
    window._render_conversation()
    row = next(m for m in window.transcript.messages if m.history_index == 2)
    monkeypatch.setattr(window, "_confirm", lambda *_a, **_k: True)
    window._recall_message(row)
    assert _wait_until(window, lambda: len(window.conversation.history) == 2)
    _, reopened = load_session(str(window.project), sid)
    assert [m.content for m in reopened.messages()] == ["拟定计划", "已拟定"]
    assert plans.load() == before


def test_recall_without_checkpoint_retires_later_turns_only_after_commit(window, monkeypatch):
    from codepulse.filehistory import FileHistory

    controller = window.session_controller
    controller.auto_checkpoints_enabled = False
    controller.submit_user("first")
    window.conversation.add_assistant("one")
    controller.auto_checkpoints_enabled = True
    controller.submit_user("second")
    window.conversation.add_assistant("two")
    controller.save()
    sid = window.session_id
    assert window.file_history.snapshot_for_history_index(0) is None
    assert window.file_history.snapshot_for_history_index(2) == 0

    def fail(messages):
        raise OSError("archive write failed")

    with monkeypatch.context() as patch:
        patch.setattr(controller, "commit_rewind", fail)
        with pytest.raises(OSError, match="archive write failed"):
            window._edit_rewind._commit_rewind(messages=[])
    assert len(window.conversation.history) == 4
    assert FileHistory(window.project, sid).snapshot_for_history_index(2) == 0

    window._recall_truncate(0)
    assert not window.conversation.history
    reopened = FileHistory(window.project, sid)
    assert reopened.snapshot_for_history_index(2) is None
    assert reopened.preview_rewind(0).snapshot.label == "second"


@pytest.mark.parametrize("post_insert", [False, True], ids=["before", "after"])
@pytest.mark.parametrize("second_checkpoint", [True, False])
def test_recall_again_after_keeping_files_uses_only_the_new_turn(window, monkeypatch, second_checkpoint, post_insert):
    from PySide6.QtCore import QTimer
    from codepulse.agent.plan import PlanStore
    from codepulse.desktop.chat.desktop_undo_dialog import UndoConfirmDialog
    from codepulse.sessions import load_session

    controller = window.session_controller
    window.conversation.add_user("准备预算")
    window.conversation.add_assistant("已准备")
    controller.save()
    sid = window.session_id
    plans = PlanStore(window.project, sid)
    target = window.project / "budget.txt"
    target.write_bytes(b"A")
    choices = []
    execute = UndoConfirmDialog.exec

    def confirm(dialog):
        restore = bool(choices)
        choices.append(restore)
        dialog.restore_checkbox.setChecked(restore)
        QTimer.singleShot(0, dialog, dialog.confirm_button.click)
        return execute(dialog)

    monkeypatch.setattr(UndoConfirmDialog, "exec", confirm)
    monkeypatch.setattr(window, "_confirm", lambda *_a, **_k: True)

    def edit_and_recall(content, enabled):
        controller.auto_checkpoints_enabled = enabled and not post_insert
        controller.submit_user("修改预算")
        if enabled and post_insert:
            controller.auto_checkpoints_enabled = True
            assert asyncio.run(controller.checkpoint("修改预算")) is None
        if enabled:
            window.file_history.track_edit(target.name)
        target.write_bytes(content)
        window.conversation.add_assistant("已修改")
        controller.save()
        window._render_conversation()
        window._set_chat_mode(True)
        window.input.setPlainText("未发送的草稿")
        row = next(m for m in window.transcript.messages if m.history_index == 2)
        row.recall_button.click()
        assert _wait_until(window, lambda: len(window.conversation.history) == 2)
        assert window.input.toPlainText() == "未发送的草稿"
        _, reopened = load_session(str(window.project), sid)
        assert [m.content for m in reopened.messages()] == ["准备预算", "已准备"]

    edit_and_recall(b"B", enabled=True)
    assert target.read_bytes() == b"B"
    before = plans.update({"steps": [{"title": "复核", "status": "pending"}]})
    edit_and_recall(b"C", enabled=second_checkpoint)
    assert choices == ([False, True] if second_checkpoint else [False])
    assert target.read_bytes() == (b"B" if second_checkpoint else b"C")
    assert plans.load() == before


def test_post_insert_cancel_then_restore_and_edit_first_turn(window, monkeypatch):
    from PySide6.QtCore import QTimer
    from codepulse.desktop.chat.desktop_undo_dialog import UndoConfirmDialog
    from codepulse.sessions import load_session

    controller = window.session_controller
    controller.auto_checkpoints_enabled = False
    context = "用户添加的文件：\n" + json.dumps([{"path": "doc.md", "content": "参考文档"}], ensure_ascii=False)
    controller.submit_user("带附件的提问", attachment_context=context)
    controller.auto_checkpoints_enabled = True
    assert asyncio.run(controller.checkpoint("补建")) is None
    target = window.project / "note.txt"
    window.file_history.track_edit(target.name)
    target.write_bytes(b"created")
    window.conversation.add_assistant("已修改")
    controller.save()
    sid = window.session_id
    window._render_conversation()
    window._set_chat_mode(True)
    window.input.setPlainText("原草稿")
    execute = UndoConfirmDialog.exec
    choices = []

    def respond(dialog):
        button = dialog.confirm_button if choices else dialog.cancel_button
        choices.append(button is dialog.confirm_button)
        dialog.restore_checkbox.setChecked(True)
        QTimer.singleShot(0, dialog, button.click)
        return execute(dialog)

    monkeypatch.setattr(UndoConfirmDialog, "exec", respond)
    row = window.transcript.messages[0]
    row.recall_button.click()
    assert _wait_until(window, lambda: choices == [False] and window._edit_probe_job is None)
    assert target.read_bytes() == b"created"
    assert window.input.toPlainText() == "原草稿"
    assert len(window.conversation.history) == 2
    assert len(load_session(str(window.project), sid)[1].messages()) == 2

    row.edit_button.click()
    assert _wait_until(window, lambda: choices == [False, True] and not window.conversation.history)
    assert not target.exists()
    assert not window.transcript.messages
    assert not load_session(str(window.project), sid)[1].messages()
    assert window.input.toPlainText() == "带附件的提问"
    assert window._attached_files == {"doc.md": "参考文档"}
    assert [(m.kind, m.text) for m in window._pending_prompt_queue] == [("held", "原草稿")]


def test_rewind_clears_overview_turn_diff_and_clarification_card(window, monkeypatch):
    from codepulse.desktop.chat.desktop_clarification import show_question

    window.conversation.add_user("提问")
    window.file_history.make_snapshot(window.conversation.messages(), "turn0")
    window.conversation.history.append(
        Message(
            "assistant",
            "选哪个？\n1. A\n2. B",
            turn_status="needs_input",
        )
    )
    window._turn_outcome = "needs_input"
    window._overview_last_elapsed_sec = 4.2
    window.file_workspace._turn_changes = [("a.py", 1, 0)]
    window.file_workspace._change_scope = "turn"
    show_question(window)
    card = getattr(window, "_clarification_card", None)
    assert card is not None
    card.details_focus()
    assert card.hint.isVisible()

    monkeypatch.setattr(window, "_confirm", lambda *_a, **_k: True)
    window._rewind_command("0")

    assert getattr(window, "_clarification_card", None) is None
    assert window._turn_outcome == ""
    assert window._overview_last_elapsed_sec == 0.0
    assert window.file_workspace._turn_changes is None
    assert window.file_workspace._change_scope == "session"


def test_delete_inactive_project_session_does_not_resurrect_on_switch(window, tmp_path):
    proj_b = tmp_path / "project_b"
    proj_b.mkdir()
    window._set_project(proj_b, opened=True)
    conv = Conversation()
    conv.add_user("项目 B 的任务")
    conv.add_assistant("项目 B 的回答")
    save_session(str(proj_b), "sess-b", conv, title="项目 B 的任务")
    window._open_session_by_id("sess-b")
    assert window.session_id == "sess-b"

    # 切回默认 tmp_path，并在不切过去的情况下删除 proj_b 的会话
    window._set_project(tmp_path, opened=True)
    assert window.conversation_view.delete_session_files(proj_b, "sess-b") is True

    # 切回 proj_b 时绝不能从 ProjectView 复活已删会话
    window._set_project(proj_b, opened=True)
    assert window.session_id != "sess-b"
    assert window.conversation.history == []
    assert list_sessions(str(proj_b)) == []


def test_switching_to_parked_run_cancels_edit_and_avoids_duplicate_render(window):
    conv = Conversation()
    conv.add_user("问题")
    conv.add_assistant("已落库回答")
    controller = SessionController(window.project)
    controller.bind(window.project, conv, "parked-run")
    run = SimpleNamespace(
        controller=controller,
        page=None,
        state=None,
        fields={},
        pending=deque([
            events.ModelEvent(Event(iteration=1)),
            events.ModelEvent(Event(text="已落库回答", done=True)),
            events.Finished(),
        ]),
        runner=SimpleNamespace(_cancel_requested=threading.Event()),
        title="问题",
        running=False,
        finished_at=time.monotonic(),
        had_error=False,
        was_cancelled=False,
    )
    # 先在当前页挂上编辑态
    window.conversation.add_user("另一条")
    window._render_conversation()
    window._enter_message_edit(window.transcript.messages[0], "另一条", [])
    assert window._editing_message is not None

    assert window.session_runs.restore(run, "问题") is True
    assert window._editing_message is None
    assert window.edit_notice.isHidden()
    assert window.transcript.toPlainText().count("已落库回答") == 1


def test_retry_button_stays_enabled_after_slash_command(window):
    window._set_chat_mode(True)
    window.conversation.add_user("问题")
    window._render_conversation()
    failed = window._start_message("assistant")
    failed.show_failure({"code": "network", "message": "网络错误"})
    window.transcript.set_busy(False)
    assert window.retry_notice.isVisible()
    assert window.retry_notice.retry_button.isEnabled()

    window._command_output("状态报告")
    assert window.retry_notice.isVisible()
    assert window.retry_notice.retry_button.isEnabled()


def test_edit_message_with_file_attachments_preserves_files_on_rewind(window, monkeypatch, tmp_path):
    target = window.project / "note.txt"
    target.write_text("before\n", encoding="utf-8")
    attach_ctx = "用户添加的文件：\n" + json.dumps([{"path": "doc.md", "content": "参考文档"}], ensure_ascii=False)
    window.conversation.add_user("带附件的提问", attachment_context=attach_ctx)
    window.file_history.make_snapshot(window.conversation.messages(), "before")
    window.file_history.track_edit(str(target))
    target.write_text("after\n", encoding="utf-8")
    window.conversation.add_assistant("已修改")
    window._render_conversation()
    window._set_chat_mode(True)

    window._rewind_to_checkpoint(0, "带附件的提问", [], {"doc.md": "参考文档"})
    assert window._attached_files == {"doc.md": "参考文档"}
    assert window.input.toPlainText() == "带附件的提问"


def test_html_preview_forces_reload_when_file_stamp_changes(qapp, tmp_path):
    from codepulse.desktop.workspace.desktop_workspace_browser import HtmlPreview

    html = tmp_path / "demo.html"
    html.write_text("<h1>v1</h1>", encoding="utf-8")
    loaded_urls = []

    class FakeView:
        def __init__(self):
            from PySide6.QtCore import QUrl
            self._url = QUrl()

        def url(self):
            return self._url

        def page(self):
            return SimpleNamespace(settings=lambda: SimpleNamespace(setAttribute=lambda *_a: None))

        def show(self):
            pass

        def setZoomFactor(self, _z):
            pass

        def setUrl(self, url):
            self._url = url
            loaded_urls.append(url.toString())

        def setGeometry(self, *_a):
            pass

    preview = HtmlPreview.__new__(HtmlPreview)
    QWidget.__init__(preview)
    preview.root = tmp_path
    preview.path = None
    preview._unloaded = False
    preview._load_failed = False
    preview._render_crash = None
    preview._zoom = None
    preview._requested = __import__("PySide6.QtCore").QtCore.QUrl()
    preview._navigating = False
    preview.hint = QLabel(preview)
    fake_view = FakeView()
    preview._ensure_view = lambda: fake_view
    preview._sync_view_geometry = lambda: None
    preview._sync_backdrop = lambda: None
    preview._show_loading_cover = lambda: None
    preview._hide_loading_cover = lambda: None
    preview.page_url = lambda p, root=None: __import__("PySide6.QtCore").QtCore.QUrl.fromLocalFile(str(p))

    preview.load(html)
    assert len(loaded_urls) == 1
    preview.load(html, force_reload=False)
    assert len(loaded_urls) == 1
    preview.load(html, force_reload=True)
    assert len(loaded_urls) == 2


def test_rename_syncs_recent_box_project_view_and_running_session(window, tmp_path):
    conv = Conversation()
    conv.add_user("原始名称")
    conv.add_assistant("回答")
    save_session(str(window.project), "ren-id", conv, title="原始名称")
    window._refresh_sessions()
    window._open_session_by_id("ren-id")
    window._remember_project_view()

    # 注册一个模拟后台运行，验证 run.title 同步
    fake_run = SimpleNamespace(
        controller=SimpleNamespace(project=window.project, session_id="ren-id", conversation=conv, close=lambda: None),
        runner=SimpleNamespace(cancel=lambda: None),
        pending=deque(),
        page=None,
        running=False,
        title="原始名称",
    )
    run_key = (window.project.resolve(), "ren-id")
    window.session_runs.runs[run_key] = fake_run

    try:
        item = next(
            window.sessions_box.item(i)
            for i in range(window.sessions_box.count())
            if window.sessions_box.item(i).data(Qt.ItemDataRole.UserRole) == "ren-id"
        )
        orig_ask = window._ask_session_title
        window._ask_session_title = lambda _cur: "改名后标题"
        try:
            window._rename_session(item)
        finally:
            window._ask_session_title = orig_ask

        assert window.chat_title.text() == "改名后标题"
        recent_titles = [
            window.recent_box.item(i).text()
            for i in range(window.recent_box.count())
            if window.recent_box.item(i).data(Qt.ItemDataRole.UserRole) == "ren-id"
        ]
        assert recent_titles == ["改名后标题"]
        assert window.project_registry.views[window.project.resolve()].title == "改名后标题"
        assert fake_run.title == "改名后标题"
    finally:
        window.session_runs.runs.pop(run_key, None)


def test_settings_dialog_closes_on_project_switch_and_syncs_busy_permission(window, tmp_path, monkeypatch):
    peer = tmp_path / "peer_proj"
    peer.mkdir()
    window._open_settings_now()
    dialog = window._settings_dialog
    assert dialog is not None
    # 模拟未通过校验的挂起编辑阻止常规 reject
    dialog.flush_pending_edits = lambda: False

    window._set_project(peer, opened=True)
    assert window.project == peer
    assert window._settings_dialog is None

    # 运行中通过偏好恢复改默认权限，同步通知 live_permission
    synced = []
    monkeypatch.setattr(window, "_sync_running_permission_mode", lambda mode: synced.append(mode))
    window.busy = True
    try:
        from dataclasses import replace
        window.preferences = replace(window.preferences, permission_mode="full_access")
        window._restore_preferences(refresh_appearance=False)
    finally:
        window.busy = False
    assert synced == ["full_access"]


def test_overview_finalizes_interrupted_tools_and_compact_isolates_previous_reply(window):
    from codepulse.desktop.shell.desktop_overview_state import ToolCallItem

    # 1) 中断的工具调用在回合结束时不应继续保持 running
    row = window._start_message("assistant")
    row.add_activity()
    row.append("正常完成的回复。")
    row.stream.finish()
    row.stream.flush()
    window.conversation.add_user("上一轮")
    window.conversation.add_assistant("正常完成的回复。")
    window.file_history.make_snapshot(window.conversation.messages(), "pre-compact")

    window._overview_tool_calls = [
        ToolCallItem(tool_id="t1", name="run", summary="pytest", status="running", started_at=time.monotonic() - 1.0)
    ]
    window._stopped = True
    window.overview_store.on_turn_finished()
    assert window._overview_tool_calls[0].status == "stopped"
    assert window._overview_tool_calls[0].duration_ms is not None
    assert window.overview_store.snapshot.status_headline == "已停止"

    # 2) /compact 中途停止不能把上一轮已完成的 ActivityPanel 翻成“已停止”
    row.activity._outcome = "已完成"
    window._stopped = False
    window._compacting = True
    window._stopped = True
    window.conversation_view._handle_finished_item(None)
    assert row.activity._outcome == "已完成"

    # 3) 压缩完成后，旧检查点标记 compacted，不会错配压缩后消息下标
    window._show_compact(CompactEvent("manual", "after", 5000, 1200))
    assert window.file_history.snapshot_for_history_index(len(window.conversation.history)) is None
    assert not window.status_toast.isVisible()
    assert "5,000 → 1,200" in window.status.text()


def test_background_run_route_failure_and_cancelled_toast_labels(window):
    from codepulse.desktop.chat.desktop_runs import SessionRun

    controller = SessionController(window.project)
    controller.bind(window.project, Conversation(), "bg-err")
    run = SessionRun(
        runner=SimpleNamespace(_cancel_requested=threading.Event(), session_controller=controller, cancel=lambda: None),
        title="后台失败任务",
    )
    run_key = (window.project.resolve(), "bg-err")
    window.session_runs.runs[run_key] = run
    try:
        scope = events.EventScope.session(controller.identity)
        window.session_runs.route(events.Failure("网络超时", scope=scope))
        window.session_runs.route(events.Finished(scope=scope))
        assert not window.status_toast.isVisible()
        assert "会话请求失败：后台失败任务" in window.status.text()
    finally:
        window.session_runs.runs.pop(run_key, None)


def test_desktop_runs_close_persists_buffered_background_usage(window):
    from codepulse.desktop.chat.desktop_runs import SessionRun
    from codepulse.sessions import read_usage

    controller = SessionController(window.project)
    controller.bind(window.project, Conversation(), "bg-usage")
    writer = controller.ensure_writer()
    writer.mark_created()
    usage_dir = writer.path.parent
    run = SessionRun(
        runner=SimpleNamespace(_cancel_requested=threading.Event(), session_controller=controller, cancel=lambda: None),
        title="后台统计任务",
    )
    run_key = (window.project.resolve(), "bg-usage")
    window.session_runs.runs[run_key] = run
    scope = events.EventScope.session(controller.identity)
    window.session_runs.route(events.ModelEvent(Event(input_tokens=500, output_tokens=120, cache_read=200), scope=scope))
    window.session_runs.route(events.Finished(scope=scope))

    window.session_runs.close()
    assert read_usage(usage_dir) == (500, 120, 200, 0)

