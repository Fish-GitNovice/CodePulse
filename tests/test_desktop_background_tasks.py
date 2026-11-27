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
from test_desktop_glass import qapp, window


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
    capsule = window.background_capsule
    assert not capsule.isVisible()

    view = start_task(hub, window, description="启动开发服务器")
    assert pump(window, lambda: capsule.isVisible()), "有后台任务时胶囊必须出现"
    assert capsule.pill.toolTip() == "1 个后台任务运行中"
    assert "1 个后台任务运行中" in capsule.pill.accessibleName()

    assert hub.cancel(view.terminal_id) == "cancelled"
    assert pump(window, lambda: "已完成" in capsule.pill.toolTip())
    # 结束后不立刻消失：面板里还要能回看这次任务的输出。
    assert capsule.isVisible()


def test_panel_lists_tasks_and_caps_height(window, hub):
    capsule = window.background_capsule
    first = start_task(hub, window, description="第一条")
    second = start_task(hub, window, description="第二条")
    assert pump(window, lambda: len(capsule._rows) == 2)

    capsule.toggle()
    QApplication.processEvents()
    assert capsule.expanded and capsule.panel.isVisible()
    assert capsule.panel_title.text() == "2 个后台任务运行中"
    from PySide6.QtCore import QPoint
    from codepulse.desktop.shell.desktop_background_tasks import PANEL_MAX_HEIGHT
    from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN
    from codepulse.desktop.theme.desktop_typography import ui_px
    # 约 4 行上限，超出滚动；当前 2 条任务必须完整落在卡面内，不能被截成一半。
    assert capsule.scroll.maximumHeight() == ui_px(PANEL_MAX_HEIGHT)
    card_bottom = capsule.popup.height() - POPUP_MARGIN
    for row in capsule._rows.values():
        row_top = row.mapTo(capsule.popup, QPoint(0, 0)).y()
        row_bottom = row_top + row.height()
        assert row_top >= POPUP_MARGIN and row_bottom <= card_bottom
        assert capsule.scroll.viewport().height() >= row.height()

    capsule.collapse()
    assert not capsule.expanded and not capsule.panel.isVisible()
    hub.cancel(first.terminal_id)
    hub.cancel(second.terminal_id)


def test_cancel_button_only_shows_on_hover(window, hub):
    capsule = window.background_capsule
    view = start_task(hub, window, description="悬停才显形")
    capsule.toggle()
    assert pump(window, lambda: view.terminal_id in capsule._rows)
    row = capsule._rows[view.terminal_id]
    assert capsule.panel.isVisible()
    assert not row.cancel_button.isVisibleTo(row)

    row.set_hover(True)
    assert row.cancel_button.isVisibleTo(row), "悬停到任务行时取消按钮要露出来"
    row.set_hover(False)
    assert not row.cancel_button.isVisibleTo(row)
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
    assert pump(window, lambda: view.terminal_id in window.background_capsule._rows)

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


def test_closing_detail_tab_keeps_process_running(window, hub):
    view = start_task(hub, window, description="关标签页不停进程")
    index = window.file_workspace.open_background_task(view.terminal_id)
    QApplication.processEvents()
    window.file_workspace.close_tab(index)
    QApplication.processEvents()
    assert hub.get(view.terminal_id).running
    hub.cancel(view.terminal_id)


def test_capsule_hides_when_session_has_no_tasks(window, hub):
    capsule = window.background_capsule
    view = start_task(hub, window, description="换个会话就看不见")
    assert pump(window, lambda: capsule.isVisible())
    # 换一个会话 id：同一批任务不属于它，胶囊应当收起。
    window.session_id = "another-session"
    assert pump(window, lambda: not capsule.isVisible())
    window.session_id = None
    hub.cancel(view.terminal_id)


def test_capsule_returns_after_session_switch_and_panel_collapses(window, hub):
    capsule = window.background_capsule
    view = start_task(hub, window, description="切回来还要在")
    assert pump(window, lambda: capsule.isVisible())
    capsule.toggle()
    assert capsule.expanded and capsule.pill.isVisibleTo(capsule)

    window.session_id = "another-session"
    assert pump(window, lambda: not capsule.isVisible())
    window.session_id = None
    # 回到原会话：胶囊重新出现，且胶囊本体（不是空面板）要露出来。
    assert pump(window, lambda: capsule.isVisible() and capsule.pill.isVisible())
    assert not capsule.expanded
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
    capsule = window.background_capsule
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
    assert capsule.expanded and capsule.popup.isVisible()
    # 弹窗外面有一圈 POPUP_MARGIN 的透明投影环：判"卡面在胶囊下方"要按卡面上沿算，
    # 直接取窗口 y 会把那圈影子当成卡面（环 16px，必然压到胶囊底边之上）。
    from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN
    assert capsule.popup.y() + POPUP_MARGIN > capsule.pill.mapToGlobal(QPoint(0, capsule.pill.height())).y()
    assert window.compose_group.geometry() == before
    QTest.keyClick(capsule.popup, Qt.Key.Key_Escape)
    QApplication.processEvents()
    assert not capsule.popup.isVisible() and not capsule.expanded
    capsule.pill.click()
    QApplication.processEvents()
    assert capsule.popup.isVisible()
    capsule.collapse()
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
    capsule = window.background_capsule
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
    # 浮层让开滚动条：胶囊右缘停在滚动条左沿之外。胶囊和滚动条都在 y≈6 这
    # 一行，贴到窗宽就会压在滚动条上（用户截图报的就是这个）。窄窗口 + 右侧
    # 面板时，28px 的紧凑胶囊会伸进阅读列右侧的留白——那是空白 gutter，不是
    # 正文，所以这里只守"不压滚动条"这一条。
    bar_left = window.transcript.verticalScrollBar().mapTo(window.stage, QPoint(0, 0)).x()
    assert capsule.geometry().right() < bar_left
    capsule.pill.click()
    QApplication.processEvents()
    assert capsule.popup.isVisible()
    capsule.collapse()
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
        window.apply_theme(theme.DARK, smooth=False)
        window.file_workspace.open_background_task(view.terminal_id)
        QApplication.processEvents()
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
