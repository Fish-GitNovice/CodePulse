"""Tests for the far-left vertical activity rail and sidebar session search."""
from __future__ import annotations

from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest

from codepulse.conversation import Conversation
from codepulse.desktop.shell.desktop_activity_rail import LeftActivityRail
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.sessions import save_session
from test_desktop_redesign import app, settle, window  # noqa: F401


def _origin(widget, root):
    return widget.mapTo(root, QPoint())


def test_left_rail_layout_and_full_width_footer(window):
    from codepulse.desktop.shell.desktop_navigation_resize import NavigationResizeHandle

    rail = window.left_rail
    sidebar = window.navigation_sidebar
    footer = sidebar.account_footer
    assert isinstance(rail, LeftActivityRail)
    assert rail.isVisible()
    # Total left panel width stays identical to the original default width (258px).
    assert sidebar.width() == NavigationResizeHandle.DEFAULT_WIDTH == 258
    assert _origin(sidebar, window).x() == 0
    assert sidebar.isAncestorOf(rail)
    assert _origin(rail, sidebar).x() == 0
    assert rail.width() == LeftActivityRail.WIDTH
    assert rail.isAncestorOf(window.schedules_button)
    assert rail.isAncestorOf(window.plugins_button)
    assert rail.isAncestorOf(window.usage_button)
    for removed in (
        "sessions_button",
        "files_button",
        "changes_button",
        "terminal_button",
        "overview_button",
        "models_button",
        "mcp_button",
        "shortcuts_button",
    ):
        assert not hasattr(rail, removed)
    # Bottom settings footer spans the full sidebar width across both rail and content column.
    assert footer is not None
    assert footer.x() == 0
    assert footer.width() == sidebar.width()
    assert rail.geometry().bottom() + 1 == footer.y()
    assert footer.isAncestorOf(window.sidebar_navigation.settings_destination)
    assert window.new_button.mapTo(sidebar, QPoint()).x() >= rail.width()

    # Collapsing the sidebar hides only the conversation column and keeps the far-left rail.
    # At the bottom, settings stacks directly above the compact avatar-only account button.
    account_chip = window.sidebar_navigation.account_chip
    settings_button = window.sidebar_navigation.settings_destination
    assert not account_chip.is_compact()
    assert not settings_button.is_compact()
    assert account_chip.y() == settings_button.y()

    window._toggle_sidebar()
    settle(window)
    assert sidebar.isVisible()
    assert sidebar.is_collapsed()
    assert sidebar.width() == LeftActivityRail.WIDTH
    assert not sidebar.content_column.isVisible()
    assert rail.isVisible()
    assert footer.width() == rail.width()
    assert account_chip.is_compact()
    assert settings_button.is_compact()
    gear_pos = _origin(settings_button, window)
    avatar_pos = _origin(account_chip, window)
    toggle_cx = _origin(window.side_toggle, window).x() + window.side_toggle.width() / 2.0
    assert gear_pos.x() + settings_button.width() / 2.0 == toggle_cx
    assert avatar_pos.x() + account_chip.width() / 2.0 == toggle_cx
    assert gear_pos.y() + settings_button.height() < avatar_pos.y()
    assert rail.geometry().bottom() + 1 == footer.y()

    window._toggle_sidebar()
    settle(window)
    assert sidebar.isVisible()
    assert not sidebar.is_collapsed()
    assert sidebar.width() == NavigationResizeHandle.DEFAULT_WIDTH == 258
    assert sidebar.content_column.isVisible()
    assert rail.isVisible()
    assert footer.width() == sidebar.width()
    assert not account_chip.is_compact()
    assert not settings_button.is_compact()
    assert account_chip.y() == settings_button.y()


def test_left_rail_destinations(window, monkeypatch):
    from codepulse.desktop.automation import desktop_automation
    from PySide6.QtCore import QThreadPool

    monkeypatch.setattr(desktop_automation, "call", lambda *_a: {"tasks": [], "runs": []})
    rail = window.left_rail

    # Scheduled tasks destination
    QTest.mouseClick(rail.schedules_button, Qt.MouseButton.LeftButton)
    settle(window)
    assert window._automation_active
    assert rail.schedules_button.isChecked()
    assert not rail.plugins_button.isChecked()

    # Plugins destination
    QTest.mouseClick(rail.plugins_button, Qt.MouseButton.LeftButton)
    settle(window)
    assert window._plugins_active
    assert rail.plugins_button.isChecked()
    assert not rail.schedules_button.isChecked()

    # Clicking plugins again toggles back to chat
    QTest.mouseClick(rail.plugins_button, Qt.MouseButton.LeftButton)
    settle(window)
    assert window.main_stack.currentWidget() is window.chat_panel
    assert not rail.plugins_button.isChecked()

    QThreadPool.globalInstance().waitForDone(3000)


def test_session_search_filters_projects_and_recent_and_restores_state(window):
    nav = window.sidebar_navigation
    search = window.session_search
    assert search.isVisible()
    assert search.placeholderText() == "搜索会话"
    assert search.mapTo(window.navigation_sidebar, QPoint()).y() > window.new_button.mapTo(window.navigation_sidebar, QPoint()).y()

    alpha = window.project / "alpha_space"
    beta = window.project / "beta_space"
    alpha.mkdir()
    beta.mkdir()
    for folder, sid, title, msg in (
        (alpha, "s-game", "二次元风格游戏设计", "我们来做一个角色立绘"),
        (alpha, "s-api", "后端接口联调", "排查登录超时"),
        (beta, "s-blog", "个人博客排版", "调整导航栏样式"),
    ):
        conv = Conversation()
        conv.add_user(msg)
        conv.add_assistant("收到")
        save_session(str(folder), sid, conv, title=title)
        window.project_registry.add(folder)

    nav.expanded.clear()
    window._refresh_sessions()
    settle(window)

    # Search by title filters both Spaces tree and Recent list and auto-expands matching space
    search.setText("二次元")
    settle(window)
    assert window.recent_box.count() == 1
    assert window.recent_box.item(0).text() == "二次元风格游戏设计"
    assert alpha in window.project_buttons
    assert beta not in window.project_buttons
    assert nav.project_lists[alpha].count() == 1
    assert nav.project_groups[alpha].reveal.expanded
    # Persisted expanded set is untouched by temporary search expansion
    assert alpha not in nav.expanded

    # Search by project name matches all sessions in that space
    search.setText("beta_space")
    settle(window)
    assert window.recent_box.count() == 1
    assert window.recent_box.item(0).text() == "个人博客排版"

    # Empty search result shows empty hints cleanly
    search.setText("完全不存在的关键词xyz")
    settle(window)
    assert window.recent_box.count() == 0
    assert window.recent_empty.isVisible()
    assert "未找到" in window.recent_empty.text()

    # Escape clears query and restores full list + collapsed space state
    search.setFocus()
    QTest.keyClick(search, Qt.Key.Key_Escape)
    settle(window)
    assert search.text() == ""
    assert window.recent_box.count() >= 3
    assert alpha in window.project_buttons and beta in window.project_buttons
    assert not nav.project_groups[alpha].reveal.expanded

    # Theme switching repaints rail & search cleanly
    for mode in (theme.DARK, theme.LIGHT):
        window.apply_theme(mode)
        settle(window)
        assert window.left_rail.isVisible()
        assert window.session_search.isVisible()


def test_session_search_caret_length_and_vertical_padding(window):
    from PySide6.QtGui import QColor, QImage

    search = window.session_search
    search.clear()
    search.setFocus()
    settle(window)
    search._sync_content_inset()
    search._measure_placeholder_ink()
    settle(window)

    interior = search.contentsRect()
    assert interior.height() > 0

    def render_search(*, with_caret: bool) -> QImage:
        previous_on = search._caret_on
        previous_native = search._native_caret_on
        previous_visible = search._caret_layer.isVisible()
        search._caret_on = with_caret
        search._native_caret_on = True
        search._caret_layer.setVisible(with_caret)
        image = QImage(search.size(), QImage.Format.Format_ARGB32)
        image.fill(QColor("#fafafa"))
        try:
            search.render(image)
        finally:
            search._caret_on = previous_on
            search._native_caret_on = previous_native
            search._caret_layer.setVisible(previous_visible)
        return image

    # Empty placeholder ink sits centered inside the pill interior with no native 1px caret leak.
    img_no_caret = render_search(with_caret=False)
    text_rows = [
        y for y in range(interior.top(), interior.bottom() + 1)
        if any(img_no_caret.pixelColor(x, y).lightness() < 210 for x in range(29, search.width() - 8))
    ]
    assert text_rows
    top_gap = text_rows[0] - interior.top()
    bottom_gap = interior.bottom() - text_rows[-1]
    assert abs(top_gap - bottom_gap) <= 1
    text_center = (text_rows[0] + text_rows[-1] + 1) / 2.0

    # No dark native caret pixels leak near cursor x when CaretLayer is hidden.
    caret_x = search.viewport().geometry().left() + search.cursorRect().x()
    leak_rows = [
        y for y in range(interior.top(), interior.bottom() + 1)
        if any(img_no_caret.pixelColor(x, y).lightness() < 100 for x in range(max(0, caret_x - 1), caret_x + 2))
    ]
    assert leak_rows == []

    # Rendered CaretLayer bar stays compact (never touching pill border) and centered on the text ink.
    rect = search._caret_rect()
    assert rect is not None
    left, top, width, height, ratio = search._caret_device_rect(rect)
    assert width >= 1
    caret_h = height / ratio
    caret_top = search.viewport().geometry().top() + top / ratio
    caret_bottom = caret_top + caret_h
    caret_center = (caret_top + caret_bottom) / 2.0
    assert caret_h <= interior.height() - 6
    assert caret_top > interior.top() + 2
    assert caret_bottom < interior.bottom() - 2
    assert abs(caret_center - text_center) <= 1.0

    # Typing CJK text keeps the caret compact and aligned with the rendered glyph ink center.
    search.setText("搜索会话")
    settle(window)
    img_cjk = render_search(with_caret=False)
    cjk_rows = [
        y for y in range(interior.top(), interior.bottom() + 1)
        if any(img_cjk.pixelColor(x, y).lightness() < 210 for x in range(29, search.width() - 26))
    ]
    assert cjk_rows
    cjk_center = (cjk_rows[0] + cjk_rows[-1] + 1) / 2.0
    cjk_rect = search._caret_rect()
    assert cjk_rect is not None
    _l, c_top, _w, c_h, c_ratio = search._caret_device_rect(cjk_rect)
    assert c_h / c_ratio <= interior.height() - 6
    cjk_caret_center = search.viewport().geometry().top() + (c_top + c_h / 2.0) / c_ratio
    assert abs(cjk_caret_center - cjk_center) <= 1.0
    search.clear()
    settle(window)


def test_left_rail_buttons_size_alignment_and_circle_fill(window):
    from PySide6.QtGui import QImage, QPainter, QRegion
    from PySide6.QtWidgets import QWidget

    from codepulse.desktop.shell.desktop_activity_rail import RailIconButton

    toggle = window.side_toggle
    assert toggle.width() == toggle.height() == 28
    assert toggle.iconSize().width() == 18
    assert RailIconButton.BOX_SIZE == 32 > toggle.width()
    assert RailIconButton.ICON_SIZE == 22 > toggle.iconSize().width()

    toggle_center_x = _origin(toggle, window).x() + toggle.width() / 2.0
    for btn in (window.schedules_button, window.plugins_button, window.usage_button):
        btn_center_x = _origin(btn, window).x() + btn.width() / 2.0
        assert btn_center_x == toggle_center_x
        assert btn.height() == RailIconButton.BOX_SIZE

    # Verify the active background is a 32x32 circle (no square corner fill at (3, 3) inside box).
    btn = window.schedules_button
    was_checked = btn.isChecked()
    btn.setChecked(True)
    try:
        image = QImage(btn.size(), QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        try:
            btn.render(painter, QPoint(0, 0), QRegion(), QWidget.RenderFlag.DrawChildren)
        finally:
            painter.end()
        box = btn._icon_box_rect()
        assert image.pixelColor(int(box.left()) + 3, 3).alpha() == 0
        assert image.pixelColor(int(box.left()) + 6, btn.height() // 2) == theme.token_color("session_selected")
    finally:
        btn.setChecked(was_checked)


def test_left_rail_renders_as_layered_open_strip_with_clean_window_bar(window):
    bar = window.window_bar
    rail = window.left_rail
    assert window.side_toggle.geometry().right() < rail.width() - 1
    assert bar.menus.geometry().left() > rail.width()

    window.showNormal()
    settle(window)
    card = rail.card_rect()
    assert card.left() >= 6.0
    assert card.top() == 0.0
    assert card.bottom() == float(rail.height())
    assert rail.width() - card.right() >= 2.0

    for mode in (theme.LIGHT, theme.DARK):
        window.apply_theme(mode, smooth=False)
        settle(window)
        bar_image = bar.grab().toImage()
        bar_scale = bar_image.devicePixelRatio() or 1.0
        # Top window command bar stays seamless without a vertical divider seam above the rail.
        seam_x = round((rail.width() - 1) * bar_scale)
        assert bar_image.pixelColor(seam_x, round((bar.height() // 2) * bar_scale)) == theme.token_color("window_bar")

        sidebar_image = window.navigation_sidebar.grab().toImage()
        sidebar_scale = sidebar_image.devicePixelRatio() or 1.0
        mid_y = round((rail.height() // 2) * sidebar_scale)
        # Outer left gutter shows the surrounding sidebar surface (extra layered depth).
        gutter_px = sidebar_image.pixelColor(round(2 * sidebar_scale), mid_y)
        assert gutter_px == theme.token_color("sidebar")
        # Inside the middle vertical band (below buttons), surface uses the subtle rail_surface fill.
        inside_x = round(card.center().x() * sidebar_scale)
        assert sidebar_image.pixelColor(inside_x, mid_y) == theme.token_color("rail_surface")
        # Left & right vertical edges use rail_border, while top end stays open (no horizontal cap line).
        left_x = round(card.left() * sidebar_scale)
        right_x = round(card.right() * sidebar_scale) - 1
        assert sidebar_image.pixelColor(left_x, mid_y) == theme.token_color("rail_border")
        assert sidebar_image.pixelColor(right_x, mid_y) == theme.token_color("rail_border")
        assert sidebar_image.pixelColor(inside_x, 0) == theme.token_color("sidebar")


def test_left_rail_inbox_runtime_home_and_badges(window):
    from types import SimpleNamespace
    from codepulse.desktop.shell.desktop_inbox import collect_inbox_items, inbox_badge_tone

    rail = window.left_rail
    # Ordering: inbox -> runtime -> divider -> schedules -> plugins -> usage
    ys = [
        rail.inbox_button.y(),
        rail.runtime_button.y(),
        rail.divider.y(),
        rail.schedules_button.y(),
        rail.plugins_button.y(),
        rail.usage_button.y(),
    ]
    assert ys == sorted(ys) and len(set(ys)) == len(ys)
    assert not hasattr(rail, "all_sessions_button")

    assert window.active_destination() == "chat"

    # Switching to Inbox & Runtime via rail buttons
    QTest.mouseClick(rail.inbox_button, Qt.MouseButton.LeftButton)
    settle(window)
    assert window.active_destination() == "chat"
    assert window.main_stack.currentWidget() is window.chat_panel
    assert window._inbox_page.isVisible()
    assert window.main_stack.indexOf(window._inbox_page) == -1
    assert rail.inbox_button.isChecked()

    QTest.mouseClick(rail.runtime_button, Qt.MouseButton.LeftButton)
    settle(window)
    assert window.active_destination() == "runtime"
    assert window.destination_title.text() == "任务中心"
    assert rail.runtime_button.isChecked()
    assert not rail.inbox_button.isChecked()

    # Returning to chat clears rail selection
    window._open_home()
    settle(window)
    assert window.active_destination() == "chat"
    assert window.main_stack.currentWidget() is window.chat_panel
    assert not rail.runtime_button.isChecked()

    # Inbox badge aggregates pending approval (warning) and finished run (accent)
    fake_run_done = SimpleNamespace(
        controller=SimpleNamespace(session_id="s-done", project=window.project),
        title="完成任务",
        waiting=False,
        had_error=False,
        running=False,
        was_cancelled=False,
        finished_at=1.0,
    )
    window.session_runs.runs[("done-key",)] = fake_run_done
    try:
        assert inbox_badge_tone(window) == "accent"
        fake_run_wait = SimpleNamespace(
            controller=SimpleNamespace(session_id="s-wait", project=window.project),
            title="等待授权任务",
            waiting=True,
            had_error=False,
            running=True,
            was_cancelled=False,
            finished_at=None,
        )
        window.session_runs.runs[("wait-key",)] = fake_run_wait
        assert inbox_badge_tone(window) == "warning"
        rail._refresh_badges(force=True)
        assert rail.inbox_button.badge_tone() == "warning"
        assert rail.inbox_button.toolTip() == "通知中心 · 1 项待处理 · 1 条未读"
        assert rail.inbox_button._badge_count == 1
        window._inbox_page._dismiss_all()
        assert [it.kind for it in collect_inbox_items(window)] == ["waiting"]

        # The badge clears as soon as the pending request resolves.
        fake_run_wait.waiting = False
        assert inbox_badge_tone(window) is None
        rail._refresh_badges(force=True)
        assert rail.inbox_button.toolTip() == "通知中心"
        assert "（" not in rail.runtime_button.toolTip()
        assert rail.plugins_button.toolTip() == "插件"
        assert rail.search_button.toolTip() == "搜索 · Ctrl+K"
    finally:
        window.session_runs.runs.pop(("done-key",), None)
        window.session_runs.runs.pop(("wait-key",), None)
        window._inbox_dismissed_keys = set()


def test_inbox_reads_unseen_automation_runs_finished_column(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from codepulse.automation.store import Store
    from codepulse.desktop.shell import desktop_inbox

    auto_dir = tmp_path / "automation"
    store = Store(auto_dir)
    proj = tmp_path / "proj"
    proj.mkdir()
    resolved = str(proj.resolve())
    store.put("t-1", resolved, {"name": "晨间巡检", "kind": "agent", "prompt": "check"}, state="active")
    run_id = store.begin({"id": "t-1", "project": resolved, "spec": {"name": "晨间巡检"}})
    store.finish(run_id, "completed", "一切正常")

    monkeypatch.setattr(desktop_inbox, "automation_home", lambda: auto_dir)
    rows = desktop_inbox.unseen_automation_runs(None, limit=10)
    assert len(rows) == 1
    assert rows[0]["id"] == run_id
    assert rows[0]["ended_at"]

    fake_win = SimpleNamespace(session_runs=SimpleNamespace(runs={}), _inbox_dismissed_keys=set())
    items = desktop_inbox.collect_inbox_items(fake_win)
    assert len(items) == 1
    assert items[0].title == "晨间巡检"
    assert items[0].subtitle == "一切正常"
    assert items[0].kind == "schedule"
    assert items[0].task_id == "t-1"


def test_automation_badge_scoped_to_project_and_seen_persists(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from codepulse.automation.store import Store
    from codepulse.desktop.shell import desktop_inbox

    auto_dir = tmp_path / "automation"
    store = Store(auto_dir)
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_a.mkdir()
    proj_b.mkdir()
    resolved_a = str(proj_a.resolve())
    store.put("t-a", resolved_a, {"name": "失败巡检", "kind": "agent", "prompt": "check"}, state="active")
    run_id = store.begin({"id": "t-a", "project": resolved_a, "spec": {"name": "失败巡检"}})
    store.finish(run_id, "failed", "目录不存在")

    monkeypatch.setattr(desktop_inbox, "automation_home", lambda: auto_dir)

    # Current project B has no unseen runs; project A has 1 failed run.
    win_b = SimpleNamespace(project=proj_b, session_runs=SimpleNamespace(runs={}), _inbox_dismissed_keys=set())
    assert desktop_inbox.automation_badge_tone(win_b) is None
    assert desktop_inbox.inbox_badge_tone(win_b) == "danger"

    win_a = SimpleNamespace(project=proj_a, session_runs=SimpleNamespace(runs={}), _inbox_dismissed_keys=set())
    assert desktop_inbox.automation_badge_tone(win_a) == "danger"

    # Explicit project=None still inspects all workspaces.
    assert desktop_inbox.automation_badge_tone(win_b, project=None) == "danger"

    # Persisting seen clears both inbox and project badges even with a fresh empty dismissed set.
    assert desktop_inbox.mark_automation_runs_seen([run_id]) == 1
    assert desktop_inbox.automation_badge_tone(win_a) is None
    assert desktop_inbox.inbox_badge_tone(win_b) is None
    assert desktop_inbox.unseen_automation_runs(None, limit=10) == []


def test_inbox_dismiss_and_missing_project_open_persist_seen(window, tmp_path, monkeypatch):
    from codepulse.automation.store import Store
    from codepulse.desktop.shell import desktop_inbox

    auto_dir = tmp_path / "automation"
    store = Store(auto_dir)
    missing_proj = tmp_path / "gone_work"
    resolved_missing = str(missing_proj.resolve())
    store.put("t-gone", resolved_missing, {"name": "残留任务", "kind": "agent", "prompt": "run"}, state="completed")
    run_gone = store.begin({"id": "t-gone", "project": resolved_missing, "spec": {"name": "残留任务"}})
    store.finish(run_gone, "failed", "NotADirectoryError: 目录名称无效")

    existing_proj = tmp_path / "real_work"
    existing_proj.mkdir()
    resolved_real = str(existing_proj.resolve())
    store.put("t-real", resolved_real, {"name": "正常任务", "kind": "agent", "prompt": "run"}, state="active")
    run_real = store.begin({"id": "t-real", "project": resolved_real, "spec": {"name": "正常任务"}})
    store.finish(run_real, "completed", "done")

    monkeypatch.setattr(desktop_inbox, "automation_home", lambda: auto_dir)
    window._inbox_dismissed_keys = set()
    window._open_inbox()
    settle(window)

    # Bell badge reflects cross-workspace failure; clock badge stays clear for current workspace.
    window.left_rail._refresh_badges(force=True)
    assert window.left_rail.inbox_button.badge_tone() == "danger"
    assert window.left_rail.schedules_button.badge_tone() is None

    # Opening missing-project item asks via _confirm instead of opening an empty AutomationPage.
    prompts = []
    monkeypatch.setattr(window, "_confirm", lambda title, detail, accept="确认": (prompts.append((title, detail, accept)), False)[1])
    items = {it.task_id: it for it in desktop_inbox.collect_inbox_items(window)}
    window._inbox_page._open_item(items["t-gone"])
    assert len(prompts) == 1
    assert "不存在" in prompts[0][0]
    assert "NotADirectoryError" in prompts[0][1]
    assert len(desktop_inbox.unseen_automation_runs(None, limit=10)) == 2

    # Confirming marks the missing-project run seen in SQLite.
    monkeypatch.setattr(window, "_confirm", lambda *_a: True)
    window._inbox_page._open_item(items["t-gone"])
    assert [r["id"] for r in desktop_inbox.unseen_automation_runs(None, limit=10)] == [run_real]

    # Dismissing all persists remaining run as seen so restarting (clearing memory set) stays clean.
    window._inbox_page._dismiss_all()
    window._inbox_dismissed_keys = set()
    assert desktop_inbox.unseen_automation_runs(None, limit=10) == []
    window.left_rail._refresh_badges(force=True)
    assert window.left_rail.inbox_button.badge_tone() is None


def test_usage_kit_tnum_kpi_typography_and_inbox_dynamic_rows(window, monkeypatch):
    from PySide6.QtWidgets import QLabel
    from codepulse.desktop.shell import desktop_inbox, desktop_runtime_panel
    from codepulse.desktop.shell.desktop_usage_kit import UsageKpiCard, usage_tone_color, usage_ui_font
    from codepulse.desktop.theme import desktop_typography as typo

    # 1. tnum=True must preserve font_base so QStyleSheet polish never resets it to 14px.
    f_tnum = usage_ui_font(11.5, 400, tnum=True)
    assert typo.font_base(f_tnum) == 11.5

    # 2. UsageKpiCard optically balances numeric values (15px bold) vs CJK status labels (13.5px medium)
    #    and preserves dark-mode hex colors without luminance remapping.
    window.apply_theme(theme.DARK, smooth=False)
    settle(window)
    window._open_runtime()
    settle(window)
    rt_page = window._runtime_page
    assert rt_page._tab == "tasks"
    assert not rt_page.findChildren(UsageKpiCard)
    assert rt_page._tab_buttons["tasks"].text().endswith(" 0")
    rt_page._mode_btn.click()
    settle(window)
    assert rt_page._tab == "overview"
    assert window.destination_title.text() == "任务中心 / 系统诊断"
    kpis = rt_page.findChildren(UsageKpiCard)
    assert len(kpis) == 4
    num_card, cjk_card = kpis[0], kpis[3]
    assert num_card._val_lbl.font().pixelSize() == typo.ui_px(15.0)
    assert int(num_card._val_lbl.font().weight()) == 700
    assert cjk_card._val_lbl.font().pixelSize() == typo.ui_px(13.5)
    assert int(cjk_card._val_lbl.font().weight()) == 500
    assert num_card._val_lbl.height() == cjk_card._val_lbl.height()
    num_card.set_data("3", "活跃", tone="green")
    assert usage_tone_color("green").name().lower() in num_card._val_lbl.styleSheet().lower()

    # 3. Runtime request rows keep numeric cells smaller than model names.
    sample = desktop_runtime_panel.RecentRequestSample(
        "s1", "demo-model", "ok", "", 2700.0, 1500.0, 120, 88.0, 1700000000.0
    )
    monkeypatch.setattr(desktop_runtime_panel, "scan_recent_requests", lambda *_a, **_kw: ([sample], []))
    rt_page.refresh()
    settle(window)
    req_rows = rt_page.findChildren(desktop_runtime_panel._RequestRow)
    assert len(req_rows) == 1
    row_labels = {lbl.text(): lbl for lbl in req_rows[0].findChildren(QLabel)}
    assert row_labels["88 t/s"].font().pixelSize() < row_labels["demo-model"].font().pixelSize()
    assert usage_tone_color("green").name().lower() in row_labels["88 t/s"].styleSheet().lower()

    # 4. A compact overlay keeps the diagnostic tab intact.
    window._open_inbox()
    settle(window)
    inbox_page = window._inbox_page
    assert window.main_stack.currentWidget() is rt_page
    assert rt_page._tab == "overview"
    # Empty state must never claim "全部已处理" / "全部已清空" or show redundant toolbar controls.
    assert "暂无新通知" in {l.text() for l in inbox_page.findChildren(QLabel) if l.isVisible()}
    assert not inbox_page._filter_toggle.isVisible()
    assert not inbox_page._clear_btn.isVisible()
    assert not inbox_page._seg.isVisible()
    assert inbox_page.isVisible()

    item = desktop_inbox.InboxItem("k-vis", "waiting", "授权确认", "等待你的授权", "CodePulse", 1700000000.0, "去授权")
    monkeypatch.setattr(desktop_inbox, "collect_inbox_items", lambda _w: [item])
    inbox_page.refresh()
    settle(window)
    assert not inbox_page._clear_btn.isVisible()
    assert not inbox_page._seg.isVisible()
    assert inbox_page._filter_toggle.isVisible()
    rows = inbox_page.findChildren(desktop_inbox._InboxRow)
    assert len(rows) == 1 and rows[0].isVisible()
    assert "需要处理  1" in {l.text() for l in inbox_page.findChildren(QLabel) if l.isVisible()}
    QTest.keyClick(inbox_page, Qt.Key.Key_Escape)
    settle(window)
    assert not inbox_page.isVisible()
    assert window.active_destination() == "runtime"
    assert window.left_rail.runtime_button.isChecked()
    assert rt_page._tab == "overview"

    # 5. KPI subtitle elides cleanly when constrained rather than hard-clipping glyphs.
    card = rt_page.findChildren(UsageKpiCard)[0]
    card.setFixedWidth(150)
    card.set_data("1", "这是一段特别长的副标题文案用于验证省略号截断行为", tone="amber")
    settle(window)
    assert card._sub_lbl.text().endswith("…")
