"""聊天面板右上角的后台任务胶囊 / 面板 / 详情标签页。"""
import sys
import time

import pytest
from PySide6.QtWidgets import QApplication

from codepulse import background
from codepulse.background import BackgroundTasks, scope_key
from codepulse.desktop.shell.desktop_background_tasks import (
    BackgroundTaskDetail, pill_text, short_title, status_text,
)
from test_desktop_glass import qapp, window  # noqa: F401


@pytest.fixture
def hub(window, monkeypatch):
    """把整个窗口切到私有注册表，测试之间不共享进程登记。"""
    private = BackgroundTasks()
    monkeypatch.setattr(background, "_HUB", private)
    monkeypatch.setattr("codepulse.desktop.shell.desktop_background_tasks.background_hub", lambda: private)
    board = window.background_board
    monkeypatch.setattr(board, "_hub", private)
    board._unsubscribe()
    board._unsubscribe = private.subscribe(board._hub_changed)
    yield private
    private.kill_all()
    private.clear()


def pump(window, predicate, timeout=8.0):
    limit = time.monotonic() + timeout
    while time.monotonic() < limit:
        time.sleep(0.02)
        QApplication.processEvents()
        window.background_board.refresh()
        if hasattr(window, "overview_store"):
            window.overview_store.refresh()
        if predicate():
            return True
    return predicate()


def start_task(hub, window, *, description="", source=None):
    """起一条能被取消的长驻命令；source 会写成临时脚本再执行。"""
    scope = scope_key(window.project, window.session_id or "")
    if source is not None:
        script = window.project / "bg_child.py"
        script.write_text(source, encoding="utf-8")
        command = f'"{sys.executable}" "{script}"'
    else:
        command = f'"{sys.executable}" -c "import time; time.sleep(30)"'
    return hub.start(command, cwd=str(window.project), description=description, scope=scope)


def test_capsule_appears_only_while_tasks_exist(window, hub):
    capsule = window.overview_capsule
    assert not capsule.isVisible()

    view = start_task(hub, window, description="启动开发服务器")
    assert pump(window, lambda: capsule.isVisible()), "有后台任务时胶囊必须出现"
    assert "1 个后台任务运行中" in capsule.pill.toolTip()

    assert hub.cancel(view.terminal_id) == "cancelled"
    assert pump(window, lambda: "已完成" in capsule.pill.toolTip())
    # 结束后不立刻消失：面板里还要能回看这次任务的输出。
    assert capsule.isVisible()


def test_panel_lists_tasks_and_caps_height(window, hub):
    ctrl = window.overview_controller
    content = ctrl.content
    first = start_task(hub, window, description="第一条")
    second = start_task(hub, window, description="第二条")
    assert pump(window, lambda: len(content._bg_rows) == 2)

    ctrl.show_floating()
    # The welcome screen has no topbar button, but its live task capsule opens this panel.
    window.reference_chrome.sync()
    QApplication.processEvents()
    assert ctrl.is_floating_visible()
    assert content.bg_section.isVisible()
    assert content.bg_header.badge.text() == "2"
    assert content.bg_list_widget.isVisible()

    ctrl.hide_floating()
    assert not ctrl.is_floating_visible()
    hub.cancel(first.terminal_id)
    hub.cancel(second.terminal_id)


def test_cancel_button_only_shows_on_hover(window, hub):
    ctrl = window.overview_controller
    content = ctrl.content
    view = start_task(hub, window, description="悬停才显形")
    ctrl.show_floating()
    assert pump(window, lambda: view.terminal_id in content._bg_rows)
    row = content._bg_rows[view.terminal_id]
    assert ctrl.is_floating_visible()
    assert not row.cancel_button.isVisibleTo(row)

    row.enterEvent(None)
    assert row.cancel_button.isVisibleTo(row), "悬停到任务行时取消按钮要露出来"
    row.leaveEvent(None)
    assert not row.cancel_button.isVisibleTo(row)
    ctrl.hide_floating()
    hub.cancel(view.terminal_id)


def test_detail_tab_streams_output(window, hub):
    source = (
        "import time\n"
        "for index in range(3):\n"
        "    print('line', index, flush=True)\n"
        "    time.sleep(0.2)\n"
        "time.sleep(30)\n"
    )
    view = start_task(hub, window, description="打印三行", source=source)
    assert pump(window, lambda: view.terminal_id in window.overview_controller.content._bg_rows)

    window.file_workspace.open_background_task(view.terminal_id)
    QApplication.processEvents()
    detail = window.file_workspace._background_pages[view.terminal_id]
    assert isinstance(detail, BackgroundTaskDetail)
    assert detail.title.text() == "打印三行"

    assert pump(window, lambda: "line 2" in detail.output.toPlainText(), timeout=20), detail.output.toPlainText()
    text = detail.output.toPlainText()
    assert text.startswith("$ ")
    # 增量写入：同一行只能出现一次，不能因为反复刷新整段重贴。
    assert text.count("line 0") == 1

    window.background_board.cancel(view.terminal_id)
    assert pump(window, lambda: "已取消" in detail.status.text())


def test_cancelled_task_keeps_output_and_status(window, hub):
    source = "import sys, time\nprint('bye', flush=True)\ntime.sleep(30)\n"
    view = start_task(hub, window, description="保留输出", source=source)
    window.file_workspace.open_background_task(view.terminal_id)
    QApplication.processEvents()
    detail = window.file_workspace._background_pages[view.terminal_id]
    assert pump(window, lambda: "bye" in detail.output.toPlainText(), timeout=20)

    assert hub.cancel(view.terminal_id) == "cancelled"
    assert pump(window, lambda: hub.get(view.terminal_id).status == "killed")
    assert pump(window, lambda: "已取消" in detail.status.text())
    assert "bye" in detail.output.toPlainText()


def test_board_cancel_returns_before_the_process_exits(window, hub):
    """界面上的取消只发请求：终止与等待在后台线程，不让点击之后的那几帧卡住。"""
    source = "import time\nprint('go', flush=True)\ntime.sleep(30)\n"
    view = start_task(hub, window, description="慢退出", source=source)
    window.file_workspace.open_background_task(view.terminal_id)
    QApplication.processEvents()
    detail = window.file_workspace._background_pages[view.terminal_id]
    assert pump(window, lambda: "go" in detail.output.toPlainText(), timeout=20)

    assert window.background_board.cancel(view.terminal_id) == "cancelling"
    assert pump(window, lambda: hub.get(view.terminal_id).status == "killed")
    assert pump(window, lambda: "已取消" in detail.status.text())


def test_closing_detail_tab_keeps_process_running(window, hub):
    view = start_task(hub, window, description="关标签页不停进程")
    index = window.file_workspace.open_background_task(view.terminal_id)
    QApplication.processEvents()
    window.file_workspace.close_tab(index)
    QApplication.processEvents()
    assert hub.get(view.terminal_id).running
    hub.cancel(view.terminal_id)


def test_capsule_hides_when_session_has_no_tasks(window, hub):
    capsule = window.overview_capsule
    view = start_task(hub, window, description="换个会话就看不见")
    assert pump(window, lambda: capsule.isVisible())
    # 换一个会话 id：同一批任务不属于它，胶囊应当收起。
    window.session_id = "another-session"
    assert pump(window, lambda: not capsule.isVisible())
    window.session_id = None
    hub.cancel(view.terminal_id)


def test_capsule_returns_after_session_switch_and_panel_collapses(window, hub):
    capsule = window.overview_capsule
    ctrl = window.overview_controller
    view = start_task(hub, window, description="切回来还要在")
    assert pump(window, lambda: capsule.isVisible())
    ctrl.show_floating()
    assert ctrl.is_floating_visible() and not capsule.isVisible()

    window.session_id = "another-session"
    ctrl.hide_floating()
    assert pump(window, lambda: not capsule.isVisible())
    window.session_id = None
    # 回到原会话：胶囊重新出现，且胶囊本体露出来。
    assert pump(window, lambda: capsule.isVisible() and capsule.pill.isVisible())
    assert not ctrl.is_floating_visible()
    hub.cancel(view.terminal_id)


def test_run_card_shows_background_identity(qapp):
    import json

    from PySide6.QtWidgets import QPlainTextEdit
    from codepulse.desktop.chat.desktop_tool_details import shell_tool_card

    payload = json.dumps({
        "background": True, "terminal_id": "term_1_deadbeef", "description": "启动 Vite",
        "command": "npm run dev", "message": "已在后台启动",
    }, ensure_ascii=False)
    card = shell_tool_card({"command": "npm run dev"}, payload, failed=False, state="end")
    text = card.findChild(QPlainTextEdit).toPlainText()
    assert "$ npm run dev" in text
    assert "term_1_deadbeef" in text
    assert "启动 Vite" in text


def test_pill_and_status_wording():
    assert pill_text(2, 3) == "2 个后台任务运行中"
    assert pill_text(0, 3) == "3 个后台任务已完成"
    assert pill_text(0, 0) == ""

    class View:
        status = "running"
        started_at = time.time() - 5
        ended_at = None

        def duration(self):
            return "5s"

    assert status_text(View()).startswith("已运行")


def test_short_title_prefers_description():
    class View:
        description = "启动 Vite"
        command = "npm run dev"

    assert short_title(View()) == "启动 Vite"

    class Long:
        description = ""
        command = "x" * 80

    assert short_title(Long()).endswith("…")


def test_capsule_is_inside_chat_upper_right_and_popup_does_not_resize_composer(window, hub):
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtTest import QTest
    window.show()
    window._set_chat_mode(True)
    view = start_task(hub, window, description="右上角任务")
    capsule = window.overview_capsule
    ctrl = window.overview_controller
    assert pump(window, lambda: capsule.isVisible())
    assert capsule.parentWidget() is window.stage
    assert window.compose_layout.indexOf(capsule) == -1
    QApplication.processEvents()
    before = window.compose_group.geometry()
    assert capsule.geometry().right() > window.stage.width() * .7
    assert capsule.y() > 0 and capsule.y() < 30
    assert window.transcript.y() == 0
    pinned = capsule.pos()
    window.transcript.verticalScrollBar().setValue(10)
    QApplication.processEvents()
    assert capsule.pos() == pinned
    window.resize(940, 700)
    QApplication.processEvents()
    window._layout_stage()
    assert capsule.geometry().right() <= window.stage.width()
    assert capsule.geometry().right() >= window.stage.width() - 40
    # 右缘是给滚动条让出来的：胶囊和滚动条同一行，不能压上去。
    assert capsule.geometry().right() < window.transcript.verticalScrollBar().mapTo(
        window.stage, QPoint(0, 0)).x()
    before = window.compose_group.geometry()
    capsule.pill.click()
    QApplication.processEvents()
    assert ctrl.is_floating_visible()
    assert window.compose_group.geometry() == before
    QTest.keyClick(ctrl.floating_card, Qt.Key.Key_Escape)
    QApplication.processEvents()
    assert not ctrl.is_floating_visible()
    capsule.pill.click()
    QApplication.processEvents()
    assert ctrl.is_floating_visible()
    ctrl.hide_floating()
    hub.cancel(view.terminal_id)


def test_task_entry_does_not_move_chat_and_compacts_with_right_panel(window, hub):
    from PySide6.QtCore import QPoint
    window.show()
    window._set_chat_mode(True)
    window._layout_stage()
    QApplication.processEvents()
    chat_before = window.transcript.geometry()
    composer_before = window.compose_group.geometry()
    view = start_task(hub, window, description="测试位置")
    capsule = window.overview_capsule
    ctrl = window.overview_controller
    assert pump(window, lambda: capsule.isVisible())
    window._layout_stage()
    assert window.transcript.geometry() == chat_before
    assert window.compose_group.geometry() == composer_before
    window.file_workspace.open_background_task(view.terminal_id)
    QApplication.processEvents()
    window._layout_stage()
    assert capsule.compact and capsule.pill.text() == '1'
    assert '1 个后台任务运行中' in capsule.pill.toolTip()
    assert capsule.width() < 90
    assert window.transcript.y() == 0
    bar_left = window.transcript.verticalScrollBar().mapTo(window.stage, QPoint(0, 0)).x()
    assert capsule.geometry().right() < bar_left
    capsule.pill.click()
    QApplication.processEvents()
    assert ctrl.is_floating_visible()
    ctrl.hide_floating()
    hub.cancel(view.terminal_id)


def test_detail_output_uses_reveal_scrollbars_and_keeps_horizontal_origin(window, hub):
    from codepulse.desktop.theme.desktop_scrollbars import RevealPlainTextEdit, RevealScrollBar

    long_line = '127.0.0.1 - - [25/Nov/2026 16:01:28] "GET /src/very/long/asset/path/for/scroll/check.js HTTP/1.1" 200 -'
    source = f"import time\nfor _ in range(3):\n    print({long_line!r}, flush=True)\ntime.sleep(30)\n"
    view = start_task(hub, window, description="滚动条检查", source=source)
    window.file_workspace.open_background_task(view.terminal_id)
    QApplication.processEvents()
    detail = window.file_workspace._background_pages[view.terminal_id]
    assert isinstance(detail.output, RevealPlainTextEdit)
    assert isinstance(detail.output.verticalScrollBar(), RevealScrollBar)
    assert isinstance(detail.output.horizontalScrollBar(), RevealScrollBar)
    assert pump(window, lambda: "check.js" in detail.output.toPlainText(), timeout=20)
    assert detail.output.horizontalScrollBar().value() == 0
    hub.cancel(view.terminal_id)


def test_open_workspace_and_background_detail_refresh_styles_on_theme_switch(window, hub):
    """Switching from dark to light while the workspace is open must refresh all child style_widget rules."""
    from codepulse.desktop.theme import desktop_theme as theme

    original = theme.current()
    view = start_task(hub, window, description="切主题验证")
    try:
        window.show()
        window.file_workspace.open_background_task(view.terminal_id)
        QApplication.processEvents()
        window.apply_theme(theme.DARK, smooth=False)
        workspace = window.file_workspace
        detail = workspace._background_pages[view.terminal_id]
        assert workspace.isVisible()

        dark_hover = theme.token("hover")
        dark_code_bg = theme.token("code_bg")
        assert dark_hover in workspace.open_button.styleSheet()
        assert dark_hover in workspace.expand_button.styleSheet()
        assert dark_code_bg in detail.output.styleSheet()

        window.apply_theme(theme.LIGHT, smooth=False)
        QApplication.processEvents()

        light_hover = theme.token("hover")
        light_ink = theme.token("ink")
        light_code_bg = theme.token("code_bg")
        assert light_hover != dark_hover
        assert light_code_bg != dark_code_bg
        for btn in (workspace.open_button, workspace.expand_button, workspace.close_panel):
            assert light_hover in btn.styleSheet()
            assert dark_hover not in btn.styleSheet()
        assert light_ink in detail.title.styleSheet()
        assert light_code_bg in detail.output.styleSheet()
        assert dark_code_bg not in detail.output.styleSheet()
    finally:
        hub.cancel(view.terminal_id)
        window.apply_theme(original, smooth=False)
        QApplication.processEvents()
