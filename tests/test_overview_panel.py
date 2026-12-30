"""任务概览面板（Overview Panel）端到端测试：后端可观测链路 + 状态中枢 + 双形态 UI。"""
from __future__ import annotations

import asyncio
import time

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse.agent import Agent, Event
from codepulse.agent.plan import PlanDoc, PlanStore, Step
from codepulse.agent_events import ToolEvent, ToolPhase
from codepulse.background import background_scope
from codepulse.conversation import Conversation
from codepulse.desktop.shell.desktop_overview_state import (
    format_elapsed_mmss,
    format_short_model_name,
    format_tool_duration,
)
from codepulse.desktop.workspace.desktop_subagent_detail import SubagentDetail
from codepulse.task import Manager, Status, SubagentSnapshot
from codepulse.tool.base import Result
from test_desktop_glass import qapp, window  # noqa: F401


# ── 1. 后端可观测链路：_forward_event / task.Manager 快照、订阅、前台内联与持久化 ──


def test_forward_event_forwards_start_end_and_context_occupancy():
    q: asyncio.Queue[Event] = asyncio.Queue(maxsize=8)
    start_ev = Event(tool=ToolEvent("t1", "read", {}, ToolPhase.START, started_at=1.0))
    ctx_ev = Event(context_used=40_000, context_size=160_000, input_tokens=1200, output_tokens=300)
    end_ev = Event(tool=ToolEvent("t1", "read", {}, ToolPhase.END, Result("ok"), duration_ms=125.0))

    Agent._forward_event(start_ev, q)
    Agent._forward_event(ctx_ev, q)
    Agent._forward_event(end_ev, q)

    items = [q.get_nowait(), q.get_nowait(), q.get_nowait()]
    assert items[0].tool is not None and items[0].tool.phase is ToolPhase.START
    assert items[1].context_used == 40_000 and items[1].context_size == 160_000
    assert items[2].tool is not None and items[2].tool.phase is ToolPhase.END
    assert q.codepulse_context_used == 40_000
    assert q.codepulse_context_size == 160_000


def test_task_manager_snapshots_subscribe_inline_and_persist(tmp_path):
    class FakeProvider:
        model = "claude-sonnet-4-5-20250929"
        context_window = 200_000

    class FakeAgent:
        provider = FakeProvider()

        async def run_to_completion(self, conv, task="", events=None):
            if events is not None:
                Agent._forward_event(
                    Event(tool=ToolEvent("t1", "grep", {}, ToolPhase.START)),
                    events,
                )
                Agent._forward_event(
                    Event(context_used=50_000, context_size=200_000, input_tokens=500, output_tokens=100),
                    events,
                )
                Agent._forward_event(
                    Event(tool=ToolEvent("t1", "grep", {}, ToolPhase.END, Result("ok"))),
                    events,
                )
            await asyncio.sleep(0.02)
            return "audit done"

    async def scenario():
        storage = tmp_path / "tasks"
        mgr = Manager(storage_dir=storage)
        notifications = []
        unsub = mgr.subscribe_change(lambda: notifications.append(1))

        # 1. 后台任务带元数据 + 会话归属 + 上下文占比
        with background_scope(tmp_path, "sess-A"):
            tid = await mgr.launch(
                FakeAgent(),
                Conversation(),
                "perf-auditor",
                "audit performance",
                subagent_type="explore",
                description="Agent & Runtime Perf Auditor",
            )
        await mgr.wait_all()
        assert len(notifications) >= 2

        snap = mgr.snapshot(tid)
        assert isinstance(snap, SubagentSnapshot)
        assert snap.status == "completed"
        assert snap.model_name == "claude-sonnet-4-5-20250929"
        assert snap.context_used == 50_000
        assert snap.context_window == 200_000
        assert snap.context_pct == pytest.approx(25.0)
        assert snap.session_id == "sess-A"
        assert snap.tool_count == 1
        assert snap.last_activity == "grep"
        assert snap.result == "audit done"

        # 会话隔离过滤：sess-B 看不到 sess-A 的任务
        assert len(mgr.snapshots(session_id="sess-A")) == 1
        assert len(mgr.snapshots(session_id="sess-B")) == 0

        # 2. 前台内联子智能体进入只读快照但不污染后台 manager.list()
        inline_events: asyncio.Queue[Event] = asyncio.Queue(maxsize=16)
        with background_scope(tmp_path, "sess-A"):
            inline_bt = mgr.begin_inline(
                FakeAgent(),
                Conversation(),
                "inline-check",
                "check ui",
                inline_events,
                subagent_type="explore",
                description="Desktop UI Perf Auditor",
            )
        assert len(mgr.list()) == 1  # 后台列表保持干净
        assert mgr.snapshot(inline_bt.id) is not None
        assert mgr.snapshot(inline_bt.id).is_inline is True
        await mgr.finish_inline(inline_bt.id, status=Status.COMPLETED, result="inline ok")
        assert mgr.snapshot(inline_bt.id).status == "completed"

        # 3. 持久化恢复元数据不丢失
        unsub()
        restored = Manager(storage_dir=storage)
        rsnap = restored.snapshot(tid)
        assert rsnap is not None
        assert rsnap.model_name == "claude-sonnet-4-5-20250929"
        assert rsnap.description == "Agent & Runtime Perf Auditor"
        assert rsnap.context_pct == pytest.approx(25.0)
        assert rsnap.session_id == "sess-A"

    asyncio.run(scenario())


def test_task_manager_inline_promotion_reuses_id_without_duplicate(tmp_path):
    class SlowProvider:
        model = "gemini-2.5-pro"
        context_window = 100_000

    class SlowAgent:
        provider = SlowProvider()

        async def run_to_completion(self, conv, task="", events=None):
            if events is not None:
                Agent._forward_event(Event(context_used=20_000, context_size=100_000), events)
            await asyncio.sleep(0.05)
            return "promoted result"

    async def scenario():
        mgr = Manager()
        events: asyncio.Queue[Event] = asyncio.Queue(maxsize=16)
        agent = SlowAgent()
        conv = Conversation()
        with background_scope(tmp_path, "sess-promote"):
            inline_bt = mgr.begin_inline(
                agent, conv, "worker", "long job", events, description="Long Audit"
            )
            work = asyncio.create_task(mgr.run_inline(agent, conv, "long job", events))
            inline_bt.work = work
            await asyncio.sleep(0.01)
            promoted_id = await mgr.adopt_running(
                agent, conv, "worker", events, work, inline_id=inline_bt.id, description="Long Audit"
            )
        assert promoted_id == inline_bt.id
        await mgr.wait_all()
        snaps = mgr.snapshots(session_id="sess-promote")
        assert len(snaps) == 1
        assert snaps[0].id == promoted_id
        assert snaps[0].is_inline is False
        assert snaps[0].status == "completed"
        assert snaps[0].context_pct == pytest.approx(20.0)

    asyncio.run(scenario())


# ── 2. 纯格式化辅助函数 ──


def test_overview_formatting_helpers():
    assert format_short_model_name("claude-sonnet-4-5-20250929") == "Sonnet 4.5"
    assert format_short_model_name("anthropic/claude-opus-4") == "Opus 4"
    assert format_short_model_name("gemini-2.5-pro") == "Gemini Pro"
    assert format_short_model_name("gpt-4o") == "GPT-4O"
    assert format_elapsed_mmss(48) == "0:48"
    assert format_elapsed_mmss(133) == "2:13"
    assert format_tool_duration(120.0) == "0.1s"
    assert format_tool_duration(1640.0) == "1.6s"
    assert format_tool_duration(15200.0) == "15s"


def test_pill_badge_centers_single_digit_optically(qapp):
    """Single-digit and multi-digit badges center glyph ink within 1px vertically/horizontally across DPRs."""
    from PySide6.QtGui import QColor, QImage
    from codepulse.desktop.shell.desktop_overview_panel import _PillBadge
    from codepulse.desktop.theme import desktop_theme as theme

    prev = theme.current()
    theme.set_theme("dark")
    try:
        for text, variant, height in (("6", "neutral", 17), ("0", "neutral", 18), ("15", "neutral", 18), ("进行中 2:17", "accent", 18)):
            badge = _PillBadge(text, variant=variant, height=height, weight=500)
            if len(text) <= 1:
                assert badge.width() == badge.height()
            for dpr in (1.0, 1.5):
                img = QImage(round(badge.width() * dpr), round(badge.height() * dpr), QImage.Format.Format_ARGB32)
                img.setDevicePixelRatio(dpr)
                img.fill(QColor(0, 0, 0, 0))
                badge.render(img)
                bg = img.pixelColor(1, img.height() // 2)
                xs, ys = [], []
                for y in range(img.height()):
                    for x in range(img.width()):
                        c = img.pixelColor(x, y)
                        if c.alpha() > 100 and max(abs(c.red() - bg.red()), abs(c.green() - bg.green()), abs(c.blue() - bg.blue())) > 30:
                            xs.append(x)
                            ys.append(y)
                assert xs and ys
                left_pad, right_pad = min(xs), img.width() - 1 - max(xs)
                top_pad, bottom_pad = min(ys), img.height() - 1 - max(ys)
                assert abs(left_pad - right_pad) <= 1, (text, dpr, left_pad, right_pad)
                assert abs(top_pad - bottom_pad) <= 1, (text, dpr, top_pad, bottom_pad)
    finally:
        theme.set_theme(prev)


def test_section_header_aligns_title_and_badge_centers(qapp):
    """Section header title text, pill badge, and chevron share the same vertical center."""
    from PySide6.QtGui import QColor, QImage
    from codepulse.desktop.shell.desktop_overview_panel import _SectionHeader

    hdr = _SectionHeader("任务进度", collapsible=True, prominent=True)
    hdr.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    hdr.set_badge("进行中 0:10", visible=True, accent=True)
    hdr.resize(260, 28)
    hdr.show()
    qapp.processEvents()
    try:
        img = QImage(hdr.size(), QImage.Format.Format_ARGB32)
        img.fill(QColor(255, 255, 255, 255))
        hdr.render(img)

        def _ink_cy(w, threshold):
            g = w.geometry()
            ys = [
                y
                for y in range(g.top(), g.bottom() + 1)
                for x in range(g.left(), g.right() + 1)
                if max(255 - img.pixelColor(x, y).red(), 255 - img.pixelColor(x, y).green(), 255 - img.pixelColor(x, y).blue()) > threshold
            ]
            assert ys
            return (min(ys) + max(ys)) / 2.0

        title_cy = _ink_cy(hdr.title_label, 40)
        badge_cy = _ink_cy(hdr.badge, 5)
        chev_cy = _ink_cy(hdr.chevron, 30)
        assert abs(title_cy - badge_cy) <= 1.0
        assert abs(title_cy - chev_cy) <= 1.0
    finally:
        hdr.close()


def test_all_overview_rows_center_align_icons_and_text(qapp):
    """Every horizontal row in OverviewPanel centers icons/indicators/badges with label text."""
    from types import SimpleNamespace
    from PySide6.QtGui import QColor, QImage
    from codepulse.background import TerminalView, running
    from codepulse.desktop.shell.desktop_overview_panel import (
        _ArtifactItemRow,
        _OverviewBgTaskRow,
        _PlanStepRow,
        _QuickActionRow,
        _SubagentRow,
        _ToolCallRow,
    )
    from codepulse.desktop.shell.desktop_overview_state import (
        ArtifactItem,
        PlanStepItem,
        SubagentItem,
        ToolCallItem,
    )

    def _check_row(row, widgets):
        row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        row.resize(260, row.sizeHint().height() or 28)
        row.show()
        qapp.processEvents()
        try:
            img = QImage(row.size(), QImage.Format.Format_ARGB32)
            img.fill(QColor(255, 255, 255, 255))
            row.render(img)
            centers = []
            for w, thresh in widgets:
                if not w.isVisible():
                    continue
                g = w.geometry()
                ys = [
                    y
                    for y in range(g.top(), g.bottom() + 1)
                    for x in range(g.left(), g.right() + 1)
                    if max(255 - img.pixelColor(x, y).red(), 255 - img.pixelColor(x, y).green(), 255 - img.pixelColor(x, y).blue()) > thresh
                ]
                assert ys
                centers.append((min(ys) + max(ys)) / 2.0)
            assert len(centers) >= 2
            assert (max(centers) - min(centers)) <= 1.0
        finally:
            row.close()

    qrow = _QuickActionRow("review", "审查", lambda: None, show_chevron=True)
    _check_row(qrow, [(qrow.icon_label, 25), (qrow.title_label, 25), (qrow.chevron, 25)])

    srow = _SubagentRow(
        SubagentItem("s1", "代码审计", "Code", "running", True, 42.0, "Sonnet 4.5", "claude", 3, "read", 5.0, False, True),
        lambda _: None,
        lambda _: None,
    )
    _check_row(srow, [(srow.icon_label, 25), (srow.title_label, 25), (srow.pct_label, 20), (srow.model_badge, 10)])

    tv = TerminalView("bg1", "npm run dev", ".", "开发服务", running, time.time() - 5, None, None, "", 0, False)
    brow = _OverviewBgTaskRow(tv, SimpleNamespace(cancel_supported=False, cancel=lambda _: None))
    _check_row(brow, [(brow.dot, 20), (brow.name, 25), (brow.status, 20)])

    arow = _ArtifactItemRow(ArtifactItem("a/b.py", "README.md", "a/b.py"), lambda _: None)
    _check_row(arow, [(arow.icon_label, 25), (arow.name_label, 25)])

    prow = _PlanStepRow(PlanStepItem("清理缓存逻辑", "in_progress"))
    _check_row(prow, [(prow.indicator, 20), (prow.text_label, 25)])

    titem = ToolCallItem("t1", "read", "README.md", "ok", 0.0, 120.0)
    trow = _ToolCallRow(titem)
    trow.update_item(titem, has_prev=False, has_next=False, now=0.0)
    _check_row(trow, [(trow.rail, 20), (trow.name_label, 25), (trow.dur_label, 20)])


def test_tool_call_row_supports_text_selection_and_topbar_icon_multidpr(qapp):
    """Verify tool timeline text supports mouse-drag selection/Ctrl+C and topbar icon includes native HiDPI sizes."""
    from PySide6.QtCore import QPoint, QSize
    from PySide6.QtGui import QKeySequence
    from codepulse.desktop.shell.desktop_overview_panel import _ToolCallRow, _svg_icon
    from codepulse.desktop.shell.desktop_overview_state import ToolCallItem

    long_desc = "Inspect workspace icon definition and stroke alignment across HiDPI scales"
    item = ToolCallItem("t_sel", "Agent", long_desc, "ok", 0.0, 210.0)
    row = _ToolCallRow(item)
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    row.resize(210, 26)
    row.update_item(item, has_prev=False, has_next=False, now=0.0)
    row.show()
    qapp.processEvents()
    try:
        lbl = row.name_label
        QTest.mousePress(lbl, Qt.MouseButton.LeftButton, pos=QPoint(1, lbl.height() // 2))
        QTest.mouseMove(lbl, pos=QPoint(48, lbl.height() // 2))
        QTest.mouseRelease(lbl, Qt.MouseButton.LeftButton, pos=QPoint(48, lbl.height() // 2))
        assert lbl.selected_text()
        assert long_desc.startswith(lbl.selected_text())

        QTest.mouseDClick(lbl, Qt.MouseButton.LeftButton, pos=QPoint(10, lbl.height() // 2))
        assert lbl.selected_text() == long_desc
        QTest.keySequence(lbl, QKeySequence(QKeySequence.StandardKey.Copy))
        assert qapp.clipboard().text() == long_desc
    finally:
        row.close()

    icon = _svg_icon("overview", "#111111", 1.0, 18, stroke=1.6)
    pm_15 = icon.pixmap(QSize(18, 18), 1.5)
    assert pm_15.width() >= 27 and pm_15.height() >= 27


# ── 3. OverviewStore 与 OverviewPanel 全功能 UI 验证 ──


def test_overview_panel_sections_and_dual_mode_docking(window):
    window.show()
    window.resize(1280, 820)
    window._set_chat_mode(True)
    QApplication.processEvents()

    store = window.overview_store
    ctrl = window.overview_controller
    content = ctrl.content

    # WorkspaceSplitter 必须严格维持双栏（绝不插入第 3 栏）
    assert window.workspace_splitter.count() == 2

    # 1. 注入审查变更统计
    store.ingest_workspace_changes("session", [("a.py", 120, 35, ""), ("b.py", 10, 5, "")])
    store.refresh(force=True)
    assert store.snapshot.diff.added == 130
    assert store.snapshot.diff.removed == 40
    assert content.review_row.added_label.text() == "+130"
    assert content.review_row.removed_label.text() == "-40"

    # 2. 注入任务进度 PlanDoc
    plan = PlanDoc(
        steps=(
            Step("排查桌面端渲染与流式热路径", "completed"),
            Step("排查启动、会话与存储 I/O 瓶颈", "in_progress"),
            Step("交叉核实瓶颈并整理优化方案", "pending"),
        )
    )
    store.on_plan_updated(plan)
    store.refresh(force=True)
    assert content.plan_header.badge.text() == "1/3"
    assert content.progress_pct_label.text() == "33%"
    assert len(content._plan_rows) == 3

    # 3. 注入工具调用时间线（带真实耗时）
    store.on_turn_started()
    store.on_tool_event(ToolEvent("call_1", "read", {"path": "src/app.py"}, ToolPhase.START, started_at=time.monotonic()))
    store.on_tool_event(ToolEvent("call_1", "read", {"path": "src/app.py"}, ToolPhase.END, Result("ok"), duration_ms=140.0))
    store.on_tool_event(ToolEvent("call_2", "Agent", {"description": "UI Auditor"}, ToolPhase.END, Result("ok"), duration_ms=1620.0))
    store.refresh(force=True)
    assert content.tools_toggle.text() == "工具调用 2"
    assert len(content._tool_rows) == 2
    assert content._tool_rows[0].dur_label.text() == "0.1s"
    assert content._tool_rows[1].dur_label.text() == "1.6s"

    # 展开工具调用列表
    content.tools_toggle.click()
    QApplication.processEvents()
    assert content._tools_expanded is True
    assert content.tools_list_widget.isVisibleTo(content)

    # 4. 宽屏点击顶栏概览按钮：同一布局内所有圆形图标按钮（顶栏、概览头、工作台查看栏）保持尺寸与正圆一致
    assert ctrl.topbar_button.size() == window.file_workspace.toggle_button.size()
    assert window.side_toggle.size() == ctrl.topbar_button.size()
    assert window.theme_toggle.size() == ctrl.topbar_button.size()
    assert ctrl.topbar_button.width() == 28 and ctrl.topbar_button.height() == 28
    assert "border-radius:14px" in ctrl.topbar_button.styleSheet()
    assert content.pin_button.size() == content.more_button.size() == ctrl.topbar_button.size()
    assert "border-radius:14px" in content.pin_button.styleSheet()
    assert "border-radius:14px" in content.more_button.styleSheet()
    assert window.file_workspace.viewer_refresh_button.size() == window.file_workspace.more_button.size()
    assert window.file_workspace.save_button.size() == window.file_workspace.more_button.size()
    assert window.file_workspace.attach_button.size() == window.file_workspace.zoom_in.size()
    compose_center_closed = window.compose_group.geometry().center().x()
    ctrl.topbar_button.click()
    QApplication.processEvents()
    assert ctrl.is_docked_visible()
    assert not ctrl.is_floating_visible()
    assert not ctrl.capsule.isVisible()
    assert window.workspace_splitter.count() == 2
    compose_center_docked = window.compose_group.geometry().center().x()
    assert compose_center_docked < compose_center_closed
    assert window.compose_group.geometry().right() <= window.stage.width()

    # 5. 点击图钉切换为紧凑浮层，折叠态底部应紧密贴合任务进度行（无冗余黑底且不裁切），Esc 可收起
    content._toggle_plan()
    ctrl.toggle_pinned()
    QApplication.processEvents()
    assert ctrl.is_floating_visible()
    assert not ctrl.is_docked_visible()
    from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN
    div_bottom = content._plan_div.mapTo(ctrl.floating_card, QPoint(0, content._plan_div.height())).y()
    plan_top = content.plan_header.mapTo(ctrl.floating_card, QPoint(0, 0)).y()
    plan_bottom = content.plan_header.mapTo(ctrl.floating_card, QPoint(0, content.plan_header.height())).y()
    card_bottom = ctrl.floating_card.height() - POPUP_MARGIN
    assert 0 <= (card_bottom - plan_bottom) <= 10
    assert abs((plan_top - div_bottom) - (card_bottom - 1 - plan_bottom)) <= 1
    QTest.keyClick(ctrl.floating_card, Qt.Key.Key_Escape)
    QApplication.processEvents()
    assert not ctrl.is_floating_visible()

    # 再次钉回右侧停靠
    ctrl.show_floating()
    ctrl.toggle_pinned()
    QApplication.processEvents()
    assert ctrl.is_docked_visible()
    assert not ctrl.is_floating_visible()
    assert not ctrl.capsule.isVisible()
    assert window.workspace_splitter.count() == 2

    # 6. 打开右侧 FileWorkspace 挤压空间时自动让位（不压扁对话区），且悬浮卡片右缘对齐对话阅读列最右侧边缘
    window.resize(1100, 760)
    for i in range(4):
        window.transcript.start_message("user", f"Msg {i} " + "x" * 60)
        window.transcript.start_message("assistant", "")
        window.transcript.append_text(f"Reply {i} " + "测试对齐对话最右侧边缘。" * 6)
    window.file_workspace.set_open(True)
    QApplication.processEvents()
    window._layout_stage()
    ctrl.relayout()
    QApplication.processEvents()
    assert not ctrl.is_docked_visible()
    assert ctrl.is_pinned()  # 记住用户钉住偏好
    if ctrl.is_floating_visible():
        from codepulse.desktop.theme.desktop_typography import ui_px
        fc_geo = ctrl.floating_card.geometry()
        fc_right = fc_geo.right() - POPUP_MARGIN + 1
        compose_right = window.compose_group.mapTo(
            window.chat_panel, window.compose_group.rect().topRight()
        ).x() + 1
        expected_right = compose_right
        nav = getattr(window, "message_navigator", None)
        if nav is not None and nav.isVisible():
            nav_top = nav.mapTo(window.chat_panel, QPoint(0, 0)).y()
            nav_bottom = nav_top + nav.height()
            card_top = fc_geo.top() + POPUP_MARGIN
            card_bottom = fc_geo.bottom() - POPUP_MARGIN + 1
            if nav_top < card_bottom + ui_px(4) and nav_bottom > card_top:
                nav_right = nav.mapTo(window.chat_panel, QPoint(nav.width(), 0)).x()
                expected_right = min(expected_right, nav_right - ui_px(18) - ui_px(4))
        assert abs(fc_right - expected_right) <= 2

    # 恢复宽屏且关掉右侧工作台后自动恢复停靠
    window.file_workspace.set_open(False)
    window.resize(1280, 820)
    QApplication.processEvents()
    ctrl.relayout()
    QApplication.processEvents()
    assert ctrl.is_docked_visible()

    ctrl.close_panel()


def test_welcome_screen_hides_overview_entry_and_restored_tasks(window):
    """未进入会话（欢迎页）时，顶栏概览图标与历史恢复任务胶囊均不得出现。"""
    window.show()
    window._set_chat_mode(False)
    window.session_id = None
    # 模拟磁盘恢复的 5 条已完成历史子智能体任务（无 session_id）
    mgr = window.project_backend.tasks
    with mgr._snapshot_lock:
        for i in range(5):
            mgr._snapshots[f"task_old{i}"] = SubagentSnapshot(
                id=f"task_old{i}",
                name=f"old-{i}",
                subagent_type="explore",
                description=f"Old task {i}",
                task="old",
                status="completed",
                model_name="claude-sonnet-4-5",
                context_used=1000,
                context_window=200_000,
                input_tokens=1000,
                output_tokens=200,
                cache_read=0,
                cache_write=0,
                tool_count=1,
                last_activity="read",
                start_time=time.monotonic() - 100,
                end_time=time.monotonic() - 90,
                session_id="",
                is_inline=False,
                result="done",
                error="",
                cancellable=False,
            )
    window.overview_store.refresh(force=True)
    QApplication.processEvents()

    ctrl = window.overview_controller
    assert len(window.overview_store.snapshot.subagents) == 0
    assert not ctrl.topbar_button.isVisible()
    assert not ctrl.capsule.isVisible()

    # 进入会话后顶栏概览入口才出现
    window._set_chat_mode(True)
    QApplication.processEvents()
    assert ctrl.topbar_button.isVisible()


def test_overview_plan_cold_loads_from_disk_and_subagent_detail_opens(window):
    # 1. 预先写入持久化 PlanStore 文件，验证切会话冷加载
    window.session_id = "cold-plan-session"
    window._overview_plan = None
    store_file = PlanStore(window.project, "cold-plan-session")
    store_file.save(PlanDoc(steps=(Step("加载历史步骤", "in_progress"), Step("校验完成", "pending"))))

    window.overview_store._plan_loaded_for = None
    window.overview_store.on_session_changed(refresh_diff=False)
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and not window.overview_store.snapshot.plan.has_steps:
        time.sleep(0.02)
        QApplication.processEvents()
    assert window.overview_store.snapshot.plan.total_count == 2
    assert window.overview_store.snapshot.plan.steps[0].title == "加载历史步骤"

    # 2. 注入子智能体只读快照，验证面板展示与点击打开 FileWorkspace 子智能体详情页
    snap = SubagentSnapshot(
        id="task_sub01",
        name="auditor",
        subagent_type="explore",
        description="Desktop UI Perf Auditor",
        task="Inspect hot paths",
        status="completed",
        model_name="claude-sonnet-4-5",
        context_used=22_000,
        context_window=200_000,
        input_tokens=22_000,
        output_tokens=1_200,
        cache_read=0,
        cache_write=0,
        tool_count=4,
        last_activity="read",
        start_time=time.monotonic() - 12.0,
        end_time=time.monotonic(),
        session_id="cold-plan-session",
        is_inline=False,
        result="Found 2 layout hotspots.",
        error="",
        cancellable=False,
    )
    mgr = window.project_backend.tasks
    with mgr._snapshot_lock:
        mgr._snapshots[snap.id] = snap
    window.overview_store.refresh(force=True)

    content = window.overview_controller.content
    assert content.subagent_section.isVisibleTo(content)
    assert "task_sub01" in content._subagent_rows
    row = content._subagent_rows["task_sub01"]
    assert row.pct_label.text() == "11%"
    assert row.model_badge.text() == "Sonnet 4.5"

    # 打开右侧 SubagentDetail 标签页
    idx = window.file_workspace.open_subagent_detail("task_sub01")
    QApplication.processEvents()
    assert idx >= 0
    detail = window.file_workspace._subagent_pages["task_sub01"]
    assert isinstance(detail, SubagentDetail)
    assert detail.title.text() == "Desktop UI Perf Auditor"
    assert "Found 2 layout hotspots." in detail.output.toPlainText()

    # 切主题不报错
    from codepulse.desktop.theme import desktop_theme as theme
    orig = theme.current()
    try:
        window.apply_theme(theme.DARK, smooth=False)
        window.apply_theme(theme.LIGHT, smooth=False)
        QApplication.processEvents()
    finally:
        window.apply_theme(orig, smooth=False)
        window.file_workspace.close_tab(idx)


def test_customize_sections_popup_stays_inside_window_and_toggles(window):
    """「⋯」自定义显示项卡片必须在浮层与停靠两种形态下严格落在主窗口边界内，且支持实时切换显隐。"""
    from PySide6.QtCore import QPoint
    from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN

    window.show()
    window.resize(1180, 760)
    window._set_chat_mode(True)
    QApplication.processEvents()

    ctrl = window.overview_controller
    content = ctrl.content
    orig_hidden = set(content._hidden_sections)

    try:
        # 1. 浮层模式下打开「自定义显示项」卡片，右边缘不得溢出主窗口
        ctrl.show_floating()
        QApplication.processEvents()
        content.more_button.click()
        QApplication.processEvents()
        popup = content._customize_popup
        assert popup is not None and popup.isVisible()
        assert popup.trigger is content.more_button

        win_right = window.mapToGlobal(QPoint(window.width(), 0)).x()
        card_right = popup.x() + popup.width() - POPUP_MARGIN
        assert card_right <= win_right
        assert (popup.width() - POPUP_MARGIN * 2) <= 180

        # 2. 子智能体 / 后台任务 / 产物在 0 条时自动隐藏；隐藏快捷区全部三项时，任务进度顶部分隔线应同步隐藏避免孤立横线
        assert content.subagent_section.isHidden()
        assert content.bg_section.isHidden()
        assert content.artifact_section.isHidden()

        for key in ("review", "files", "terminal"):
            content.set_section_enabled(key, False)
        QApplication.processEvents()
        assert content.review_row.isHidden()
        assert content.files_row.isHidden()
        assert content.terminal_row.isHidden()
        assert content._plan_div.isHidden()

        # 恢复其中一项后分隔线重新出现
        content.set_section_enabled("review", True)
        QApplication.processEvents()
        assert not content.review_row.isHidden()
        assert not content._plan_div.isHidden()

        # 3. 停靠到右侧贴边时打开「自定义显示项」卡片，同样不得溢出主窗口右缘；且停靠卡面高度按内容数量收缩
        content._close_more_menu()
        content._apply_accordion(None)
        content.render(window.overview_store.snapshot)
        ctrl._activate_dock()
        QApplication.processEvents()
        assert ctrl.is_docked_visible()
        assert ctrl.dock_frame.card.height() < ctrl.dock_frame.height() - 120
        content.more_button.click()
        QApplication.processEvents()
        popup2 = content._customize_popup
        assert popup2 is not None and popup2.isVisible()
        win_right2 = window.mapToGlobal(QPoint(window.width(), 0)).x()
        card_right2 = popup2.x() + popup2.width() - POPUP_MARGIN
        assert card_right2 <= win_right2

        # 4. 历史会话消息时间戳自动还原「已完成 M:SS」状态胶囊；任务进度行在折叠态仍保持主标题色与常显展开箭头
        from codepulse.conversation import Message
        window.conversation.history = [
            Message(role="user", content="hello", created_at=1000.0),
            Message(role="assistant", content="world", created_at=1516.0),
        ]
        window.overview_store.refresh(force=True)
        QApplication.processEvents()
        assert window.overview_store.snapshot.has_completed_turn is True
        assert window.overview_store.snapshot.turn_elapsed_text == "8:36"
        assert content.plan_header.title_label.property("prominent") is True
        assert content.plan_header.chevron.isVisibleTo(content)
        assert content.plan_header.badge.isVisibleTo(content)
        assert content.plan_header.badge.text() == "已完成 8:36"
        assert content.plan_header.badge._variant == "neutral"

        # 5. 运行中态显示浅蓝「进行中 M:SS」胶囊与常显箭头
        window.busy = True
        window._turn_started = time.monotonic() - 65.0
        window.overview_store.refresh(force=True)
        QApplication.processEvents()
        try:
            assert content.plan_header.badge.isVisibleTo(content)
            assert content.plan_header.badge.text().startswith("进行中 ")
            assert content.plan_header.badge._variant == "accent"
            assert content.plan_header.chevron.isVisibleTo(content)
        finally:
            window.busy = False
            window._turn_started = None
            window.overview_store.refresh(force=True)
    finally:
        content._close_more_menu()
        content._hidden_sections = orig_hidden
        content._save_hidden_sections()
        content.render(window.overview_store.snapshot)
        ctrl.close_panel()


def test_overview_completed_turn_without_plan_shows_done_and_history_tools(window):
    """Verify completed turns without PlanDoc show done state and parsed history tools."""
    from codepulse.llm import Message, ToolResultBlock, ToolUseBlock

    window.show()
    window.resize(1180, 760)
    window._set_chat_mode(True)
    QApplication.processEvents()

    ctrl = window.overview_controller
    content = ctrl.content
    store = window.overview_store
    orig_history = list(window.conversation.history)
    orig_tool_calls = getattr(window, "_overview_tool_calls", None)
    orig_elapsed = getattr(window, "_overview_last_elapsed_sec", 0.0)
    orig_plan = getattr(window, "_overview_plan", None)
    orig_expanded = content._plan_expanded

    try:
        ctrl.show_floating()
        QApplication.processEvents()

        # 1. 纯初始空闲态仍保持「当前会话就绪」
        window.conversation.history = []
        window._overview_tool_calls = []
        window._overview_last_elapsed_sec = 0.0
        window._overview_plan = None
        store.refresh(force=True)
        QApplication.processEvents()
        idle_snap = store.snapshot
        assert idle_snap.has_completed_turn is False
        assert idle_snap.status_headline == "当前会话就绪"
        assert idle_snap.status_kind == "idle"
        assert len(idle_snap.tool_calls) == 0

        # 2. 历史消息中的 ToolUseBlock + ToolResultBlock 能被还原到时间线并显示「已完成」
        window.conversation.history = [
            Message(role="user", content="inspect overview", created_at=1000.0),
            Message(
                role="assistant",
                content="checking",
                tool_uses=[
                    ToolUseBlock(
                        tool_use_id="call_1",
                        name="grep_search",
                        input={"pattern": "span_text"},
                    )
                ],
                created_at=1002.0,
            ),
            Message(
                role="user",
                content="",
                tool_results=[ToolResultBlock(tool_use_id="call_1", content="ok", is_error=False)],
                created_at=1005.0,
            ),
            Message(role="assistant", content="all done", created_at=1065.0),
        ]
        store.refresh(force=True)
        QApplication.processEvents()

        done_snap = store.snapshot
        assert done_snap.has_completed_turn is True
        assert done_snap.plan.has_steps is False
        assert done_snap.status_headline == "已完成"
        assert done_snap.status_kind == "done"
        assert done_snap.turn_elapsed_text == "1:05"
        assert len(done_snap.tool_calls) == 1
        assert done_snap.tool_calls[0].name == "grep_search"
        assert done_snap.tool_calls[0].status == "ok"

        if not content._plan_expanded:
            content._toggle_plan()
        QApplication.processEvents()

        assert content.status_headline.text() == "已完成"
        assert content.progress_pct_label.isVisibleTo(content)
        assert content.progress_pct_label.text() == "1:05"
        assert content.plan_header.badge.isVisibleTo(content)
        assert content.plan_header.badge.text() == "1"
        assert content.plan_header.badge._variant == "neutral"
        assert content.tools_scroll.isVisibleTo(content)
        assert not content.tools_bar_widget.isVisibleTo(content)
        assert content.scroll.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        assert content.tools_scroll.verticalScrollBarPolicy() != Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        assert len(content._tool_rows) == 1

        # 3. 失败与停止状态映射为「已失败」与「已停止」
        window.conversation.history[-1].turn_status = "failed"
        store.refresh(force=True)
        assert store.snapshot.status_headline == "已失败"
        assert store.snapshot.status_kind == "failed"

        window.conversation.history[-1].turn_status = "cancelled"
        store.refresh(force=True)
        assert store.snapshot.status_headline == "已停止"
        assert store.snapshot.status_kind == "cancelled"
    finally:
        window.conversation.history = orig_history
        window._overview_tool_calls = orig_tool_calls if orig_tool_calls is not None else []
        window._overview_last_elapsed_sec = orig_elapsed
        window._overview_plan = orig_plan
        if content._plan_expanded != orig_expanded:
            content._toggle_plan()
        store.refresh(force=True)
        ctrl.close_panel()


def test_overview_active_timer_ticks_and_finished_turn_with_background_shows_done(window):
    """Verify active turn badge ticks live and completed turns show done even with background tasks."""
    from types import SimpleNamespace
    from codepulse.background import TerminalView, running

    window.show()
    window.resize(1180, 760)
    window._set_chat_mode(True)
    QApplication.processEvents()

    ctrl = window.overview_controller
    content = ctrl.content
    store = window.overview_store
    orig_busy = window.busy
    orig_started = getattr(window, "_turn_started", None)
    orig_stage = getattr(window, "_turn_stage", "")
    orig_elapsed = getattr(window, "_overview_last_elapsed_sec", 0.0)
    orig_history = list(window.conversation.history)
    orig_plan = getattr(window, "_overview_plan", None)
    orig_tools = list(getattr(window, "_overview_tool_calls", []) or [])
    orig_board = getattr(window, "background_board", None)
    orig_expanded = content._plan_expanded

    try:
        ctrl.show_floating()
        QApplication.processEvents()
        if content._plan_expanded:
            content._toggle_plan()
        window.conversation.history = []
        window._overview_plan = None

        # 1. 运行中：_ticker 启动并随 _on_tick 推进「进行中 M:SS」读数
        window.busy = True
        window._turn_started = time.monotonic() - 76.0
        store.refresh(force=True)
        QApplication.processEvents()
        assert store._ticker.isActive()
        assert content.plan_header.badge.text() == "进行中 1:16"
        assert content.plan_header.badge._variant == "accent"

        window._turn_started -= 2.0
        store._on_tick()
        QApplication.processEvents()
        assert content.plan_header.badge.text() == "进行中 1:18"

        # 2. 即使 busy=True 且 _turn_started 缺失，也不回落到静态历史耗时，仍从动态起点计时
        window._turn_started = None
        window._overview_last_elapsed_sec = 76.0
        store._busy_fallback_started = None
        store.refresh(force=True)
        assert store.snapshot.turn_elapsed_sec < 5.0
        store._busy_fallback_started = time.monotonic() - 3.0
        store._on_tick()
        assert store.snapshot.turn_elapsed_text == "0:03"

        # 3. 轮次已结束但仍有后台 Shell 运行时，任务进度行显示「已完成 1:16」而非冻结的「进行中 1:16」
        window.busy = False
        window._overview_last_elapsed_sec = 76.0
        window.background_board = SimpleNamespace(
            tasks=(
                TerminalView(
                    terminal_id="bg1",
                    command="npm run dev",
                    cwd=".",
                    description="dev server",
                    status=running,
                    started_at=time.time() - 5.0,
                    ended_at=None,
                    exit_code=None,
                    signal="",
                    output_bytes=0,
                    truncated=False,
                ),
            ),
            active_count=1,
            cancel_supported=False,
        )
        store.refresh(force=True)
        QApplication.processEvents()
        assert store.snapshot.has_active_work is True
        assert store.snapshot.is_busy is False
        assert store.snapshot.has_completed_turn is True
        assert content.plan_header.badge.text() == "已完成 1:16"
        assert content.plan_header.badge._variant == "neutral"

        # 4. 有步骤且运行中：3/4 胶囊呈浅蓝强调态，阶段文案带 (N秒) 计时，read 工具行直接显示文件名
        window.background_board = orig_board
        window.busy = True
        window._turn_started = time.monotonic() - 22.0
        window._turn_stage = "正在思考"
        window._overview_plan = PlanDoc(
            steps=(
                Step("Step 1", "completed"),
                Step("Step 2", "completed"),
                Step("Step 3", "completed"),
                Step("Cap browser tabs in WorkspaceBrowser", "in_progress"),
            )
        )
        store.on_tool_event(
            ToolEvent("call_read", "read", {"path": "src/desktop_overview_panel.py"}, ToolPhase.END, Result("ok"), duration_ms=100.0)
        )
        store.refresh(force=True)
        store._stage_started_at = time.monotonic() - 9.2
        store.refresh(force=True)
        QApplication.processEvents()
        if not content._plan_expanded:
            content._toggle_plan()
        QApplication.processEvents()
        assert content.plan_header.badge.text() == "3/4"
        assert content.plan_header.badge._variant == "accent"
        assert store.snapshot.status_headline == "正在思考 (9秒)"
        assert content.progress_pct_label.text() == "75%"
        assert content._tool_rows[0].name_label.text() == "desktop_overview_panel.py"
    finally:
        window.busy = orig_busy
        window._turn_started = orig_started
        window._turn_stage = orig_stage
        window._overview_last_elapsed_sec = orig_elapsed
        window.conversation.history = orig_history
        window._overview_plan = orig_plan
        window._overview_tool_calls = orig_tools
        window.background_board = orig_board
        store._busy_fallback_started = None
        store._stage_text = ""
        store._stage_started_at = 0.0
        if content._plan_expanded != orig_expanded:
            content._toggle_plan()
        store.refresh(force=True)
        ctrl.close_panel()


def test_overview_pin_button_hidpi_and_active_state(window):
    from PySide6.QtCore import QEvent, QPointF, QSize
    from PySide6.QtGui import QEnterEvent

    window.show()
    window.resize(1280, 820)
    window._set_chat_mode(True)
    QApplication.processEvents()

    from dataclasses import replace

    ctrl = window.overview_controller
    content = ctrl.content
    orig_pinned = ctrl.is_pinned()
    orig_theme = window.preferences.theme
    try:
        ctrl.show_floating()
        for mode in ("dark", "light"):
            window._apply_settings(replace(window.preferences, theme=mode))
            content.sync_theme()
            if ctrl.is_pinned():
                ctrl.toggle_pinned()
            QApplication.processEvents()
            btn = content.pin_button
            assert btn.property("pinned") is False
            pm_idle = btn.icon().pixmap(QSize(16, 16), 2.0)
            assert pm_idle.devicePixelRatio() >= 1.5
            assert pm_idle.width() >= 24

            def _icon_ink_score(pm):
                img = pm.toImage()
                w, h = img.width(), img.height()
                opaque = []
                for y in range(h):
                    for x in range(w):
                        c = img.pixelColor(x, y)
                        if c.alpha() > 40:
                            luma = (c.red() + c.green() + c.blue()) / 3.0
                            opaque.append((x, y, luma))
                center_alpha = img.pixelColor(w // 2, h // 2).alpha()
                return len(opaque), sum(v[2] for v in opaque) / len(opaque), center_alpha

            idle_cnt, idle_luma, idle_center = _icon_ink_score(pm_idle)
            assert idle_center == 0  # 未固定斜向镂空：正中透明

            QApplication.sendEvent(btn, QEnterEvent(QPointF(8, 8), QPointF(8, 8), QPointF(8, 8)))
            QApplication.processEvents()
            hover_cnt, hover_luma, hover_center = _icon_ink_score(btn.icon().pixmap(QSize(16, 16), 2.0))
            assert hover_center == 0
            if mode == "dark":
                assert hover_luma > idle_luma + 15
            else:
                assert hover_luma < idle_luma - 15
            QApplication.sendEvent(btn, QEvent(QEvent.Type.Leave))
            QApplication.processEvents()

            ctrl.toggle_pinned()
            QApplication.processEvents()
            assert ctrl.is_docked_visible()
            assert btn.property("pinned") is True
            pm_pinned = btn.icon().pixmap(QSize(16, 16), 2.0)
            pinned_cnt, _, pinned_center = _icon_ink_score(pm_pinned)
            assert pinned_center > 200  # 固定竖直实心图钉：中心实心填充
            assert pinned_cnt > idle_cnt
    finally:
        window._apply_settings(replace(window.preferences, theme=orig_theme))
        content.sync_theme()
        if ctrl.is_pinned() != orig_pinned:
            ctrl.toggle_pinned()
        ctrl.close_panel()


def test_docked_overview_splitter_threshold_single_pass(window):
    """滑动右侧工作台跨过停靠临界线时，概览让位/恢复在单次 _layout_stage 内完成、不二次重排。"""
    from codepulse.desktop.shell.desktop_overview_panel import STAGE_MIN_WIDTH
    from codepulse.desktop.theme.desktop_typography import ui_px

    assert STAGE_MIN_WIDTH == 340
    window.show()
    window.resize(1400, 860)
    window._set_chat_mode(True)
    window._set_sidebar_visible(False)
    ctrl = window.overview_controller
    orig_pinned = ctrl.is_pinned()
    calls = []
    orig_layout_stage = window._layout_stage

    def _tracked_layout():
        calls.append((window.chat_panel.width(), window.stage.width(), ctrl.is_docked_visible()))
        return orig_layout_stage()

    try:
        if not ctrl.is_pinned():
            ctrl.toggle_pinned()
        if not ctrl.is_docked_visible():
            ctrl.toggle()
        window.file_workspace.set_open(True)
        window.workspace_splitter.moveSplitter(860, 1)
        window._layout_stage()
        QApplication.processEvents()
        assert ctrl.is_docked_visible()

        threshold = ctrl.dock_frame.dock_total_width() + ui_px(STAGE_MIN_WIDTH)
        window._layout_stage = _tracked_layout
        window.workspace_splitter.begin_live_drag()

        # 1. 向左拖窄跨过临界线：一次 flush_resize 只跑一遍 _layout_stage，舞台立即拿回全宽且平滑转为钉住暂挂浮层不消失
        calls.clear()
        window.workspace_splitter._pending_position = threshold - 40
        window.workspace_splitter.flush_resize()
        assert len(calls) == 1
        assert not ctrl.is_docked_visible()
        assert ctrl.is_floating_visible()
        assert ctrl.content.pin_button.property("pinned") is True
        assert ctrl._dock_suspended is True
        assert window.stage.width() == window.chat_panel.width()

        # 按住右侧工作台分隔条滑动时，浮层概览绝不因外部点击而被意外关闭
        divider = window.file_workspace.divider
        QTest.mousePress(divider, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, divider.rect().center())
        QApplication.processEvents()
        assert ctrl.is_floating_visible()
        QTest.mouseRelease(divider, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, divider.rect().center())
        QApplication.processEvents()

        # 2. 向右拖宽跨回临界线：同样单次 _layout_stage 完成恢复停靠并收起浮层
        calls.clear()
        window.workspace_splitter._pending_position = threshold + 60
        window.workspace_splitter.flush_resize()
        assert len(calls) == 1
        assert ctrl.is_docked_visible()
        assert not ctrl.is_floating_visible()
        assert window.stage.width() == window.chat_panel.width() - ctrl.dock_frame.dock_total_width()

        # 3. 即使在未钉住的普通浮层模式下，按住右侧面板分隔条也不关闭浮层
        ctrl.toggle_pinned()
        QApplication.processEvents()
        assert ctrl.is_floating_visible()
        assert ctrl.content.pin_button.property("pinned") is False
        QTest.mousePress(divider, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, divider.rect().center())
        QApplication.processEvents()
        assert ctrl.is_floating_visible()
        QTest.mouseRelease(divider, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, divider.rect().center())
        QApplication.processEvents()
    finally:
        window.workspace_splitter.finish_live_drag()
        window._layout_stage = orig_layout_stage
        window.file_workspace.set_open(False)
        if ctrl.is_pinned() != orig_pinned:
            ctrl.toggle_pinned()
        ctrl.close_panel()


def test_overview_softens_quiet_failures_and_resolved_nonzero_run_retries(window):
    """Quiet discovery trials and resolved exact run retries stay neutral instead of painting error dots."""
    import json
    from codepulse.agent_events import ToolEvent, ToolPhase
    from codepulse.llm import Message, ToolResultBlock, ToolUseBlock
    from codepulse.tool import Result

    store = window.overview_controller.store
    orig_history = list(window.conversation.history)
    orig_tool_calls = list(getattr(window, "_overview_tool_calls", []) or [])
    try:
        # 1. Live events: quiet read failure -> notice; nonzero run resolved by identical ok rerun -> notice;
        #    unrelated failing run stays error.
        store.on_turn_started()
        store.on_tool_event(ToolEvent(
            "live_read_miss", "read", {"path": "missing.txt"}, ToolPhase.END,
            Result("not found", True, "file_not_found"), "failed",
        ))
        store.on_tool_event(ToolEvent(
            "live_run_fail", "run", {"command": "pytest"}, ToolPhase.END,
            Result('{"exit_code":1}', True, "nonzero_exit"), "uncertain",
        ))
        store.on_tool_event(ToolEvent(
            "live_run_other", "run", {"command": "ruff check"}, ToolPhase.END,
            Result('{"exit_code":1}', True, "nonzero_exit"), "uncertain",
        ))
        store.on_tool_event(ToolEvent(
            "live_run_pass", "run", {"command": "pytest"}, ToolPhase.END,
            Result('{"exit_code":0}', False, "ok"), "completed",
        ))
        live_statuses = {item.tool_id: item.status for item in window._overview_tool_calls}
        assert live_statuses == {
            "live_read_miss": "notice",
            "live_run_fail": "notice",
            "live_run_other": "error",
            "live_run_pass": "ok",
        }

        # 2. History projection matches the same classification.
        window._overview_tool_calls = []
        window.conversation.history = [
            Message(role="user", content="verify", created_at=100.0),
            Message(
                role="assistant",
                content="",
                tool_uses=[
                    ToolUseBlock("h_read", "read", {"path": "missing.txt"}),
                    ToolUseBlock("h_fail", "run", {"command": "pytest"}),
                    ToolUseBlock("h_other", "run", {"command": "ruff check"}),
                    ToolUseBlock("h_pass", "run", {"command": "pytest"}),
                ],
                created_at=101.0,
            ),
            Message(
                role="user",
                content="",
                tool_results=[
                    ToolResultBlock("h_read", json.dumps({"content": "not found", "code": "file_not_found", "is_error": True}), True, execution_status="failed"),
                    ToolResultBlock("h_fail", json.dumps({"content": "1 failed", "code": "nonzero_exit", "is_error": True}), True, execution_status="uncertain"),
                    ToolResultBlock("h_other", json.dumps({"content": "lint err", "code": "nonzero_exit", "is_error": True}), True, execution_status="uncertain"),
                    ToolResultBlock("h_pass", json.dumps({"content": "passed", "code": "ok", "is_error": False}), False, execution_status="completed"),
                ],
                created_at=102.0,
            ),
            Message(role="assistant", content="done", created_at=105.0),
        ]
        store._hist_tools_sig = None
        store.refresh(force=True)
        hist_statuses = {item.tool_id: item.status for item in store.snapshot.tool_calls}
        assert hist_statuses == {
            "h_read": "notice",
            "h_fail": "notice",
            "h_other": "error",
            "h_pass": "ok",
        }
    finally:
        window.conversation.history = orig_history
        window._overview_tool_calls = orig_tool_calls
        store._hist_tools_sig = None
        store.refresh(force=True)


def test_overview_tracks_static_previews_and_history_bg_and_subagents(window):
    """会话内 start_preview、历史后台命令与历史子智能体均真实进入概览面板并支持查看或停止。"""
    import json
    from codepulse.background import background_scope
    from codepulse.conversation import Message, ToolResultBlock, ToolUseBlock
    from codepulse.tool.static_preview import previews

    window.show()
    window._set_chat_mode(True)
    orig_session = window.session_id
    orig_history = list(window.conversation.history)
    orig_chat = bool(getattr(window, "showing_chat", False))
    store = window.overview_store
    board = window.background_board
    ctrl = window.overview_controller
    content = ctrl.content

    try:
        window.session_id = "preview-and-history-session"
        entry = window.project / "demo_preview.html"
        entry.write_text("<!doctype html><title>Demo</title><h1>OK</h1>", encoding="utf-8")

        # 1. 无会话作用域的本地 HTML 打开不会污染后台任务；0 条时分区隐藏；带会话作用域的 start_preview 自动进入后台任务并显现
        previews.start(entry)
        board.refresh()
        store.refresh(force=True)
        assert not any(t.terminal_id.startswith("preview:") for t in store.snapshot.background_tasks)
        assert content.bg_section.isHidden()
        assert content.subagent_section.isHidden()

        with background_scope(window.project, window.session_id):
            info = previews.start(entry, scope=(str(window.project), window.session_id))
        board.refresh()
        store.refresh(force=True)
        preview_tasks = [t for t in store.snapshot.background_tasks if t.terminal_id.startswith("preview:")]
        assert len(preview_tasks) == 1
        assert preview_tasks[0].running is True
        assert preview_tasks[0].command == info["url"]
        assert content.bg_section.isVisibleTo(content)
        assert content.bg_header.badge.text() == "1"
        assert content.bg_header.chevron.isVisibleTo(content)

        # 界面上的取消只发请求：停止预览服务要等 HTTP 服务器收尾，放在工作线程里做，
        # 结果经 ``cancel_settled`` 回到界面线程。
        settled: list[tuple[str, str]] = []

        def record_settled(terminal_id: str, outcome: str) -> None:
            settled.append((terminal_id, outcome))

        board.cancel_settled.connect(record_settled)
        assert board.cancel(preview_tasks[0].terminal_id) == "cancelling"
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not settled:
            time.sleep(0.02)
            QApplication.processEvents()
        board.cancel_settled.disconnect(record_settled)
        assert settled == [(preview_tasks[0].terminal_id, "cancelled")]
        store.refresh(force=True)
        stopped = [t for t in store.snapshot.background_tasks if t.terminal_id == preview_tasks[0].terminal_id]
        assert len(stopped) == 1 and not stopped[0].running

        # 2. 重启/回看历史会话时，只还原最近一轮的后台与内联子智能体，按命令去重并标记为已结束
        from codepulse.desktop.shell.desktop_background_tasks import status_text

        window.conversation.history = [
            Message(role="user", content="第一轮启动后端", created_at=10.0),
            Message(
                role="assistant",
                content="",
                tool_uses=[
                    ToolUseBlock("old_bg", "run", {"command": "mvn spring-boot:run", "run_in_background": True, "description": "旧轮次 Spring Boot"}),
                    ToolUseBlock("old_sub", "Agent", {"description": "旧轮次子智能体", "subagent_type": "research", "prompt": "旧检查"}),
                ],
                created_at=11.0,
            ),
            Message(
                role="user",
                content="",
                tool_results=[
                    ToolResultBlock("old_bg", json.dumps({"background": True, "terminal_id": "term_old_1", "command": "mvn spring-boot:run", "cwd": str(window.project)}), False),
                    ToolResultBlock("old_sub", "旧结果", False),
                ],
                created_at=12.0,
            ),
            Message(role="user", content="启动服务并派发检查", created_at=100.0),
            Message(
                role="assistant",
                content="",
                tool_uses=[
                    ToolUseBlock("bg_call_1", "run", {"command": "python -m http.server 8123", "run_in_background": True, "description": "本地测试服务"}),
                    ToolUseBlock("bg_call_2", "run", {"command": "python -m http.server 8123", "run_in_background": True, "description": "本地测试服务"}),
                    ToolUseBlock("sub_call", "Agent", {"description": "代码审查助手", "subagent_type": "research", "prompt": "检查静态页面", "model": "claude-sonnet-4-5"}),
                ],
                created_at=101.0,
            ),
            Message(
                role="user",
                content="",
                tool_results=[
                    ToolResultBlock("bg_call_1", json.dumps({"background": True, "terminal_id": "term_hist_1", "command": "python -m http.server 8123", "cwd": str(window.project)}), False),
                    ToolResultBlock("bg_call_2", json.dumps({"background": True, "terminal_id": "term_hist_2", "command": "python -m http.server 8123", "cwd": str(window.project)}), False),
                    ToolResultBlock("sub_call", "已完成静态页面检查", False),
                ],
                created_at=102.0,
            ),
        ]
        board.refresh()
        store.refresh(force=True)
        QApplication.processEvents()

        hist_bgs = [t for t in store.snapshot.background_tasks if t.terminal_id.startswith("hist_bg:")]
        assert len(hist_bgs) == 1
        assert hist_bgs[0].terminal_id == "hist_bg:term_hist_2"
        assert hist_bgs[0].status == "historical"
        assert status_text(hist_bgs[0]) == "已结束"
        assert not any("old_1" in t.terminal_id or "旧轮次" in t.description for t in store.snapshot.background_tasks)

        assert not any(s.title == "旧轮次子智能体" for s in store.snapshot.subagents)
        assert any(s.title == "代码审查助手" and s.role == "research" for s in store.snapshot.subagents)
        hist_sub = next(s for s in store.snapshot.subagents if s.title == "代码审查助手")
        sub_snap = store.subagent_snapshot(hist_sub.id)
        assert sub_snap is not None and sub_snap.result == "已完成静态页面检查"
        assert int(content.bg_header.badge.text()) == 2
        assert int(content.subagent_header.badge.text()) == 1

        # 3. 实时进程存在同命令时不再追加重复的 hist_bg 记录；回到欢迎页（无会话且不在聊天态）不泄露历史后台任务
        board._hub.start("python -m http.server 8123", cwd=str(window.project), description="本地测试服务", scope=board.scope())
        board.refresh()
        store.refresh(force=True)
        QApplication.processEvents()
        same_cmd = [t for t in store.snapshot.background_tasks if "8123" in t.command]
        assert len(same_cmd) == 1 and not same_cmd[0].terminal_id.startswith("hist_bg:")
        board._hub.kill_scope(board.scope())

        window.session_id = None
        window._set_chat_mode(False)
        board.refresh()
        store.refresh(force=True)
        assert not any(t.terminal_id.startswith("hist_bg:") for t in store.snapshot.background_tasks)
        assert not any(s.id.startswith("hist_sub:") for s in store.snapshot.subagents)
    finally:
        previews.close()
        window.session_id = orig_session
        window._set_chat_mode(orig_chat)
        window.conversation.history = orig_history
        board.refresh()
        store._hist_subagent_sig = None
        store.refresh(force=True)



def test_capsule_opened_floating_pin_button_docks_on_first_click(window):
    """通过胶囊打开未固定浮层后，首次点击图钉按钮必须立即停靠（不能空点一次）。"""
    from codepulse.desktop.shell.desktop_overview_state import OverviewSnapshot, PlanSnapshot, PlanStepItem

    window.show()
    window.resize(1280, 820)
    window._set_chat_mode(True)
    window.file_workspace.set_open(False)
    ctrl = window.overview_controller
    store = window.overview_store
    orig_pinned = ctrl.is_pinned()
    orig_snap = store.snapshot
    try:
        if not ctrl.is_pinned():
            ctrl.toggle_pinned()
        ctrl.close_panel()
        store.snapshot = OverviewSnapshot(
            plan=PlanSnapshot(
                steps=(PlanStepItem("步骤一", "in_progress"),),
                done_count=0,
                total_count=1,
                progress_pct=0,
                source="plan",
            ),
            is_busy=True,
            turn_elapsed_sec=3.0,
            turn_elapsed_text="0:03",
        )
        ctrl.capsule.sync()
        QApplication.processEvents()
        assert ctrl.capsule.isVisible()

        # 点击右上角胶囊打开浮层：图钉应为未固定态且控制器偏好同步为 False
        QTest.mouseClick(ctrl.capsule.pill, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        assert ctrl.is_floating_visible()
        assert not ctrl.is_docked_visible()
        assert ctrl.content.pin_button.property("pinned") is False
        assert not ctrl.is_pinned()

        # 首次点击图钉按钮：立即切换为右侧停靠，无需点第二次
        QTest.mouseClick(ctrl.content.pin_button, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        assert ctrl.is_docked_visible()
        assert not ctrl.is_floating_visible()
        assert ctrl.content.pin_button.property("pinned") is True
        assert ctrl.is_pinned()

        # 再次点击图钉按钮：立即切回未固定浮层
        QTest.mouseClick(ctrl.content.pin_button, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        assert ctrl.is_floating_visible()
        assert not ctrl.is_docked_visible()
        assert ctrl.content.pin_button.property("pinned") is False
        assert not ctrl.is_pinned()
    finally:
        store.snapshot = orig_snap
        ctrl.content.render(orig_snap)
        if ctrl.is_pinned() != orig_pinned:
            ctrl.toggle_pinned()
        ctrl.close_panel()


def test_capsule_hides_historical_tasks_uses_muted_done_dot_and_auto_dismisses(window, monkeypatch):
    """历史任务不再常驻右上角胶囊；实时任务结束后转灰点并延时自动收起，点开概览仍可查看。"""
    from codepulse.background import TerminalView, completed, running
    from codepulse.desktop.shell import desktop_overview_controller as ov_ctrl
    from codepulse.desktop.shell.desktop_overview_state import OverviewSnapshot, SubagentItem

    window.show()
    window.resize(1280, 820)
    window._set_chat_mode(True)
    ctrl = window.overview_controller
    store = window.overview_store
    orig_snap = store.snapshot
    drawn_colors = []

    class RecordingPainter(ov_ctrl.QPainter):
        def setBrush(self, brush):
            try:
                drawn_colors.append(brush.color().rgb())
            except Exception:
                pass
            super().setBrush(brush)

    try:
        ctrl.close_panel()
        # 1. 历史还原会话：面板可查历史后台任务，但右上角胶囊保持隐藏
        hist_snap = OverviewSnapshot(
            session_id="hist-sess-1",
            background_tasks=(
                TerminalView(
                    terminal_id="hist_bg:term_1",
                    command="python -m http.server 8123",
                    cwd=".",
                    description="本地静态服务",
                    status="historical",
                    started_at=100.0,
                    ended_at=100.0,
                    exit_code=0,
                    signal="",
                    output_bytes=0,
                    truncated=False,
                ),
            ),
            subagents=(
                SubagentItem(
                    id="hist_sub:1",
                    title="代码审查",
                    role="research",
                    status="completed",
                    running=False,
                    context_pct=None,
                    model_label="Pro",
                    model_full="Pro",
                    tool_count=2,
                    last_activity="",
                    elapsed_sec=3.0,
                    is_inline=True,
                    cancellable=False,
                    session_id="hist-sess-1",
                ),
            ),
        )
        store.snapshot = hist_snap
        ctrl.capsule.sync()
        QApplication.processEvents()
        assert not hist_snap.has_any_capsule_activity
        assert not ctrl.capsule.isVisible()

        # 2. 实时后台任务运行中 -> 胶囊可见，运行状态为 running
        live_snap = OverviewSnapshot(
            session_id="live-sess-2",
            background_tasks=(
                TerminalView(
                    terminal_id="term_live_1",
                    command="npm run dev",
                    cwd=".",
                    description="dev",
                    status=running,
                    started_at=200.0,
                    ended_at=None,
                    exit_code=None,
                    signal="",
                    output_bytes=0,
                    truncated=False,
                ),
            ),
            running_background=1,
        )
        store.snapshot = live_snap
        ctrl.capsule.sync()
        QApplication.processEvents()
        assert ctrl.capsule.isVisible()
        assert ctrl.capsule.pill._state == "running"
        assert "1 个后台任务运行中" in ctrl.capsule.pill.toolTip()

        # 3. 实时任务结束 -> 圆点改为 muted 灰调（非 positive 绿），文案「已结束」，且延时到期后自动收起
        done_snap = OverviewSnapshot(
            session_id="live-sess-2",
            background_tasks=(
                TerminalView(
                    terminal_id="term_live_1",
                    command="npm run dev",
                    cwd=".",
                    description="dev",
                    status=completed,
                    started_at=200.0,
                    ended_at=215.0,
                    exit_code=0,
                    signal="",
                    output_bytes=0,
                    truncated=False,
                ),
            ),
            running_background=0,
        )
        store.snapshot = done_snap
        ctrl.capsule.sync()
        QApplication.processEvents()
        assert ctrl.capsule.isVisible()
        assert ctrl.capsule.pill._state == "done"
        assert ctrl.capsule.pill.toolTip() == "1 个后台任务已完成"
        assert ctrl.capsule._linger_timer.isActive()

        monkeypatch.setattr(ov_ctrl, "QPainter", RecordingPainter)
        ctrl.capsule.pill.grab()
        positive_rgb = ov_ctrl.theme.token_color("positive").rgb()
        assert positive_rgb not in drawn_colors

        ctrl.capsule._on_linger_timeout()
        QApplication.processEvents()
        assert not ctrl.capsule.isVisible()

        # 4. 新任务再度运行时胶囊立即恢复可见
        store.snapshot = live_snap
        ctrl.capsule.sync()
        QApplication.processEvents()
        assert ctrl.capsule.isVisible()
    finally:
        store.snapshot = orig_snap
        ctrl.content.render(orig_snap)
        ctrl.capsule.sync()
        ctrl.close_panel()


def test_compact_capsule_renders_vector_glyph_and_count_pill_without_kanji(window):
    """紧凑态无计数时不显示单字「概」，而是绘制圆形矢量微标；有计数时显示带状态圆点的迷你胶囊。"""
    from codepulse.desktop.shell.desktop_overview_state import OverviewSnapshot, PlanSnapshot, PlanStepItem

    window.show()
    window.resize(1280, 820)
    window._set_chat_mode(True)
    ctrl = window.overview_controller
    store = window.overview_store
    orig_snap = store.snapshot
    try:
        ctrl.close_panel()
        window.file_workspace.show()
        QApplication.processEvents()

        # 1. 运行中但无子智能体/后台任务计数 -> 22x22 圆形微标，不再显示 "概"
        busy_snap = OverviewSnapshot(session_id="compact-1", is_busy=True, turn_elapsed_text="5s")
        store.snapshot = busy_snap
        ctrl.capsule.sync()
        QApplication.processEvents()
        assert ctrl.capsule.compact
        assert ctrl.capsule.pill.text() == ""
        assert ctrl.capsule.pill.width() == ctrl.capsule.pill.height()
        assert ctrl.capsule.pill.grab().size().width() > 0

        # 2. 有任务进度但无计数 -> 圆形进度环
        plan_snap = OverviewSnapshot(
            session_id="compact-1",
            is_busy=False,
            plan=PlanSnapshot(
                steps=(
                    PlanStepItem(title="步骤一", status="completed"),
                    PlanStepItem(title="步骤二", status="in_progress"),
                ),
                done_count=1,
                total_count=2,
            ),
        )
        store.snapshot = plan_snap
        ctrl.capsule.sync()
        QApplication.processEvents()
        assert ctrl.capsule.pill.text() == ""
        assert ctrl.capsule.pill._plan_done == 1
        assert ctrl.capsule.pill._plan_total == 2
        assert ctrl.capsule.pill.grab().size().width() > 0

        # 3. 失败态无计数 -> 圆形叉号微标
        failed_snap = OverviewSnapshot(
            session_id="compact-1",
            status_kind="failed",
            plan=PlanSnapshot(
                steps=(PlanStepItem(title="步骤一", status="in_progress"),),
                done_count=0,
                total_count=1,
            ),
        )
        store.snapshot = failed_snap
        ctrl.capsule.sync()
        QApplication.processEvents()
        assert ctrl.capsule.pill.text() == ""
        assert ctrl.capsule.pill._state == "failed"
        assert ctrl.capsule.pill.grab().size().width() > 0

        # 4. 有后台/子智能体计数 -> 迷你胶囊带状态圆点 + 数字（宽度大于高度）
        count_snap = OverviewSnapshot(session_id="compact-1", running_subagents=2)
        store.snapshot = count_snap
        ctrl.capsule.sync()
        QApplication.processEvents()
        assert ctrl.capsule.pill.text() == "2"
        assert ctrl.capsule.pill.width() > ctrl.capsule.pill.height()
        assert ctrl.capsule.pill.grab().size().width() > 0
    finally:
        ctrl.capsule.pill._anim_timer.stop()
        window.file_workspace.hide()
        store.snapshot = orig_snap
        ctrl.content.render(orig_snap)
        ctrl.capsule.sync()
        ctrl.close_panel()



def test_capsule_stays_expanded_when_chat_panel_has_room(window):
    """未开右侧栏时按对话面板宽度决定展开，不能因正文右侧留白收窄而误缩成圆环。"""
    from codepulse.desktop.shell.desktop_overview_state import OverviewSnapshot

    window.show()
    window._set_chat_mode(True)
    window.file_workspace.hide()
    ctrl = window.overview_controller
    store = window.overview_store
    orig_snap = store.snapshot
    try:
        ctrl.close_panel()
        store.snapshot = OverviewSnapshot(session_id="expand-1", is_busy=True, turn_elapsed_text="40:14")
        for size in ((940, 700), (1080, 820), (1280, 820)):
            window.resize(*size)
            window._layout_stage()
            ctrl.capsule.sync()
            QApplication.processEvents()
            assert not ctrl.capsule.compact, f"{size} 对话面板足够宽，不应收成紧凑圆环"
            assert ctrl.capsule.pill.text() == "40:14"
            assert "运行中 40:14" in ctrl.capsule.pill.toolTip()

        # 宽屏下即使展开右侧栏，只要留白足够也不强制收起。
        window.resize(1920, 1080)
        window.file_workspace.show()
        window._layout_stage()
        ctrl.capsule.sync()
        QApplication.processEvents()
        assert not ctrl.capsule.compact
        assert ctrl.capsule.pill.text() == "40:14"
        assert "运行中 40:14" in ctrl.capsule.pill.toolTip()
    finally:
        ctrl.capsule.pill._anim_timer.stop()
        window.file_workspace.hide()
        store.snapshot = orig_snap
        ctrl.content.render(orig_snap)
        ctrl.capsule.sync()
        ctrl.close_panel()


def test_overview_reflects_partial_blocked_and_needs_input(window):
    from codepulse.conversation import Conversation
    from codepulse.desktop.shell.desktop_overview_state import OverviewStore

    cases = [
        ("answered", {"status": "partial"}, "已完成", "done"),
        ("answered", {"status": "needs_attention"}, "已完成", "done"),
        ("blocked", None, "已完成", "done"),
        ("needs_input", None, "等待你补充", "waiting"),
    ]
    orig_conv = window.conversation
    orig_busy, orig_stopped, orig_err = window.busy, window._stopped, window._last_error
    try:
        for turn_status, report, expected_headline, expected_kind in cases:
            conv = Conversation()
            conv.add_user("任务")
            conv.add_assistant("回复", turn_status=turn_status, completion_report=report)
            window.conversation = conv
            window.busy = False
            window._stopped = False
            window._last_error = ""
            window._overview_last_elapsed_sec = 0.0
            window._overview_tool_calls = ()
            window._overview_plan = None
            store = OverviewStore(window)
            try:
                store.refresh(force=True)
                assert store.snapshot.status_headline == expected_headline
                assert store.snapshot.status_kind == expected_kind
            finally:
                store._ticker.stop()
    finally:
        window.conversation = orig_conv
        window.busy, window._stopped, window._last_error = orig_busy, orig_stopped, orig_err


def test_task_progress_redesign_helpers_dup_hints_and_filters(window):
    """Verify tool classification, detail extraction, distinct-dir dup hints, and filter strip behavior."""
    from codepulse.desktop.shell.desktop_overview_state import (
        OverviewSnapshot,
        ToolCallItem,
        classify_tool_call,
        extract_tool_detail,
        tool_category_label,
    )

    assert classify_tool_call("find") == "search"
    assert classify_tool_call("grep_search") == "search"
    assert classify_tool_call("read") == "read"
    assert classify_tool_call("edit") == "edit"
    assert classify_tool_call("run") == "run"
    assert classify_tool_call("invoke_subagent") == "agent"
    assert tool_category_label("search") == "查找"
    assert extract_tool_detail("read", {"path": "risk-api/pom.xml"}) == "risk-api/pom.xml"
    assert extract_tool_detail("run", {"description": "查看状态", "command": "git status -s"}) == "git status -s"

    calls = (
        ToolCallItem("t1", "find", "RiskGuard", "ok", 0.0, None, "RiskGuard"),
        ToolCallItem("t2", "read", "pom.xml", "ok", 0.0, None, "risk-api/pom.xml"),
        ToolCallItem("t3", "read", "pom.xml", "ok", 0.0, None, "risk-core/pom.xml"),
        ToolCallItem("t4", "edit", "review.md", "ok", 0.0, None, "docs/review.md"),
        ToolCallItem("t5", "edit", "review.md", "ok", 0.0, None, "docs/review.md"),
        ToolCallItem("t6", "run", "测试", "error", 0.0, None, "pytest -q"),
    )
    ctrl = window.overview_controller
    content = ctrl.content
    orig_expanded = content._plan_expanded
    orig_filter = content._tool_filter
    orig_user_toggled = content._plan_user_toggled
    try:
        hints = content._compute_dup_hints(calls)
        # 同名文件来自不同目录时才展示父目录提示；同目录重复不浪费宽度
        assert hints == {"t2": "risk-api", "t3": "risk-core"}

        content._plan_user_toggled = True
        content._set_section_expanded("plan", True)
        snap = OverviewSnapshot(
            status_headline="已完成",
            status_kind="done",
            has_completed_turn=True,
            turn_elapsed_sec=81,
            turn_elapsed_text="1:21",
            tool_calls=calls,
        )
        content.render(snap)
        assert content.status_meta_label.text() == "6 次调用 · 失败 1"
        assert content.tool_breakdown_bar.isVisibleTo(content) or not content.tool_breakdown_bar.isHidden()
        assert not content.tools_filter_strip.isHidden()
        assert len(content._tool_rows) == 6
        assert content._tool_rows[1].hint_label.text() == "risk-api ·"
        assert content._tool_rows[2].hint_label.text() == "risk-core ·"
        assert content._tool_rows[3].hint_label.isHidden()
        assert content._tool_rows[5].dur_label.text() == "失败"

        # 切换到异常筛选后仅保留失败条目
        content._tool_filter = "issues"
        content.render(snap)
        assert len(content._tool_rows) == 1
        assert content._tool_rows[0].tool_id == "t6"

        # 若新快照不存在异常，自动重置回 all
        ok_only = OverviewSnapshot(
            status_headline="已完成",
            status_kind="done",
            has_completed_turn=True,
            tool_calls=(calls[0], calls[1]),
        )
        content.render(ok_only)
        assert content._tool_filter == "all"
        assert len(content._tool_rows) == 2
    finally:
        content._tool_filter = orig_filter
        content._plan_user_toggled = orig_user_toggled
        content._set_section_expanded("plan", orig_expanded)
        content.render(window.overview_store.snapshot)


def test_status_summary_card_semantics_and_bar_click_filter(window):
    """Status card differentiates blocked vs failed, preserves plain meta text, and clicks toggle issues filter."""
    from PySide6.QtCore import QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    from codepulse.desktop.shell.desktop_overview_state import OverviewSnapshot, ToolCallItem

    calls = (
        ToolCallItem("t1", "read", "a.py", "ok", 0.0, 80.0, "src/a.py"),
        ToolCallItem("t2", "run", "pytest", "error", 0.0, 120.0, "pytest -q"),
        ToolCallItem("t3", "read", "b.py", "ok", 0.0, 50.0, "src/b.py"),
    )
    content = window.overview_controller.content
    orig_snap = window.overview_store.snapshot
    orig_expanded = content._plan_expanded
    orig_filter = content._tool_filter
    orig_user_toggled = content._plan_user_toggled
    try:
        content._plan_user_toggled = True
        content._set_section_expanded("plan", True)

        done_issues = OverviewSnapshot(
            status_headline="已完成",
            status_kind="done",
            has_completed_turn=True,
            turn_elapsed_sec=74,
            turn_elapsed_text="1:14",
            tool_calls=calls,
        )
        window.overview_store.snapshot = done_issues
        content.render(done_issues)
        assert content.status_meta_label.text() == "3 次调用 · 失败 1"
        assert content.status_meta_label._segments == [("3 次调用", None), ("失败 1", "error")]
        assert content.status_orb._has_issues is True
        assert content.status_orb._issue_tone == "error"
        assert content.progress_pct_label._tone == "neutral"

        busy_snap = OverviewSnapshot(
            status_headline="正在准备工具调用",
            status_kind="busy",
            is_busy=True,
            turn_elapsed_sec=10,
            turn_elapsed_text="0:10",
            tool_calls=calls + (ToolCallItem("t4", "run", "build", "running", 1.0, None, "build"),),
        )
        content.render(busy_snap)
        assert content.progress_pct_label._tone == "running"
        assert content.status_meta_label._segments == [
            ("4 次调用", None),
            ("执行中 1", "running"),
            ("失败 1", "error"),
        ]

        blocked_snap = OverviewSnapshot(
            status_headline="未完成",
            status_kind="blocked",
            has_completed_turn=True,
            last_turn_status="blocked",
            turn_elapsed_sec=52,
            turn_elapsed_text="0:52",
            tool_calls=calls,
        )
        content.render(blocked_snap)
        assert content.progress_pct_label._tone == "warning"

        failed_snap = OverviewSnapshot(
            status_headline="已失败",
            status_kind="failed",
            has_completed_turn=True,
            last_turn_status="failed",
            turn_elapsed_sec=38,
            turn_elapsed_text="0:38",
            tool_calls=calls,
        )
        content.render(failed_snap)
        assert content.progress_pct_label._tone == "danger"

        # 点击健康条切换异常筛选（再次点击回到全部）
        content.render(done_issues)
        bar = content.tool_breakdown_bar
        bar.resize(200, 5)
        for expected in ("issues", "all"):
            pos = QPointF(bar.rect().center())
            ev = QMouseEvent(
                QMouseEvent.Type.MouseButtonRelease,
                pos,
                pos,
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
            )
            bar.mouseReleaseEvent(ev)
            assert content._tool_filter == expected
    finally:
        window.overview_store.snapshot = orig_snap
        content._tool_filter = orig_filter
        content._plan_user_toggled = orig_user_toggled
        content._set_section_expanded("plan", orig_expanded)
        content.render(orig_snap)


def test_overview_card_has_no_spurious_scroll_slack_across_ui_scales(window):
    """Overview outer scroll area must not gain a 3-5px dead range when the card fits."""
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QWheelEvent
    from codepulse.desktop.shell.desktop_overview_state import ToolCallItem
    from codepulse.desktop.theme import desktop_typography as typography
    from codepulse.desktop.theme.desktop_scaling import controller as typography_controller

    app = QApplication.instance()
    ctrl = window.overview_controller
    content = ctrl.content
    orig_size = typography._ui_font_size
    orig_tools = list(getattr(window, "_overview_tool_calls", []) or [])
    orig_plan = getattr(window, "_overview_plan", None)
    orig_elapsed = getattr(window, "_overview_last_elapsed_sec", 0.0)
    orig_expanded = content._plan_expanded
    orig_user_toggled = content._plan_user_toggled
    orig_prefer_pinned = ctrl._prefer_pinned
    orig_geo = window.size()
    try:
        window.resize(1200, 900)
        window._set_chat_mode(True)
        window._overview_plan = None
        window._overview_last_elapsed_sec = 147.0
        window._overview_tool_calls = [
            ToolCallItem(
                tool_id=f"t{i}",
                name="run",
                summary=f"检查策略与状态 {i}",
                status="error" if i == 4 else "ok",
                duration_ms=300.0,
            )
            for i in range(9)
        ]
        ctrl._prefer_pinned = True
        ctrl._activate_dock()
        content._plan_user_toggled = True
        content._set_section_expanded("plan", True)

        typo_ctrl = typography_controller(app)
        for fs in (13, 14, 15, 16, 17, 18):
            if typo_ctrl is not None:
                typo_ctrl.apply(fs)
            else:
                typography.set_ui_font_size(fs)
            window.overview_store.refresh(force=True)
            ctrl.place_docked()
            QApplication.processEvents()

            ml = content.status_meta_label
            assert ml.minimumSizeHint().height() == ml.sizeHint().height(), f"fs={fs}"
            sb = content.scroll.verticalScrollBar()
            assert sb.maximum() == 0, f"fs={fs}: vp={content.scroll.viewport().height()} body={content.body.height()}"

            # Verify wheeling up/down at top of quick actions does not move body.
            pos = QPointF(content.scroll.viewport().rect().center())
            for dy in (-120, 120):
                ev = QWheelEvent(
                    pos,
                    pos,
                    QPoint(0, 0),
                    QPoint(0, dy),
                    Qt.MouseButton.NoButton,
                    Qt.KeyboardModifier.NoModifier,
                    Qt.ScrollPhase.NoScrollPhase,
                    False,
                )
                QApplication.sendEvent(content.scroll.viewport(), ev)
                QApplication.processEvents()
                assert sb.value() == 0, f"fs={fs}, dy={dy}"
                assert content.body.y() == 0, f"fs={fs}, dy={dy}"

        # Collapsing the plan section shrinks cleanly and keeps scroll range at 0.
        content._set_section_expanded("plan", False)
        ctrl.place_docked()
        QApplication.processEvents()
        assert content.scroll.verticalScrollBar().maximum() == 0
    finally:
        typo_ctrl = typography_controller(app)
        if typo_ctrl is not None:
            typo_ctrl.apply(orig_size)
        else:
            typography.set_ui_font_size(orig_size)
        window._overview_tool_calls = orig_tools
        window._overview_plan = orig_plan
        window._overview_last_elapsed_sec = orig_elapsed
        content._plan_user_toggled = orig_user_toggled
        content._set_section_expanded("plan", orig_expanded)
        ctrl._prefer_pinned = orig_prefer_pinned
        ctrl.close_panel()
        window.resize(orig_geo)
        window.overview_store.refresh(force=True)
        QApplication.processEvents()


def test_topbar_artifact_badge_and_overview_artifact_auto_expand(window):
    """顶栏概览按钮保持 28x28，收起态在右上角叠印产物轻角标；点开后自动展开产物区并收起角标。"""
    from PySide6.QtGui import QColor, QImage
    from codepulse.conversation import Message, ToolResultBlock, ToolUseBlock
    from codepulse.desktop.theme import desktop_theme as theme
    from codepulse.tool import Result

    ctrl = window.overview_controller
    store = window.overview_store
    content = ctrl.content
    btn = ctrl.topbar_button
    orig_history = list(window.conversation.history)
    orig_user_toggled = content._artifacts_user_toggled
    orig_enabled = content.is_section_enabled("artifacts")
    orig_theme = theme.current()

    window.show()
    window.resize(1180, 760)
    window._set_chat_mode(True)
    ctrl.close_panel()
    QApplication.processEvents()

    html_path = window.project / "pelican-lighthouse-ride.html"
    html_path.write_text("<!doctype html><h1>Pelican</h1>", encoding="utf-8")

    try:
        # 1. 空会话：无角标
        window.conversation.history = []
        content._artifacts_user_toggled = False
        content.set_section_enabled("artifacts", True)
        store.refresh(force=True)
        QApplication.processEvents()
        assert btn.width() == 28 and btn.height() == 28
        assert btn.artifact_badge_count == 0
        assert btn.toolTip() == "任务概览"

        # 2. 交付产物后：保持 28x28，角标显示 1，浅/深主题右上角均绘制强调色角标像素
        window.conversation.history = [
            Message("user", "画一个鹈鹕动画"),
            Message("assistant", "", tool_uses=[ToolUseBlock("d1", "deliver", {"path": html_path.name})]),
            Message("user", "", tool_results=[ToolResultBlock("d1", Result("ok").to_content())]),
            Message("assistant", "已生成。"),
        ]
        store.refresh(force=True)
        QApplication.processEvents()
        assert btn.width() == 28 and btn.height() == 28
        assert btn.artifact_badge_count == 1
        assert btn.toolTip() == "任务概览 · 1 个产物"

        for mode in ("light", "dark"):
            theme.set_theme(mode)
            btn.sync_theme()
            QApplication.processEvents()
            img = QImage(btn.size(), QImage.Format.Format_ARGB32)
            img.fill(QColor(0, 0, 0, 0))
            btn.render(img)
            accent = theme.token_color("accent")
            accent_hits = sum(
                1
                for y in range(16)
                for x in range(12, 28)
                if img.pixelColor(x, y) == accent
            )
            assert accent_hits >= 20, f"mode={mode}, accent_hits={accent_hits}"

        # 3. 点击顶栏按钮展开概览：角标收起，产物区自动展开并显示文件行
        btn.click()
        QApplication.processEvents()
        assert ctrl.is_open()
        assert btn.artifact_badge_count == 0
        assert content.artifact_section.isVisibleTo(content)
        assert content._artifacts_expanded is True
        assert content.artifact_header.badge.text() == "1"
        assert str(html_path.resolve()) in content._artifact_rows

        # 4. 收起概览后角标恢复；在显示项里关闭「产物」则角标同步隐藏
        ctrl.close_panel()
        QApplication.processEvents()
        assert btn.artifact_badge_count == 1
        content.set_section_enabled("artifacts", False)
        QApplication.processEvents()
        assert btn.artifact_badge_count == 0
        content.set_section_enabled("artifacts", True)
        QApplication.processEvents()
        assert btn.artifact_badge_count == 1

        # 5. 本地文件删除且无快照时：自动过滤无效产物，角标归零
        html_path.unlink()
        store.refresh(force=True)
        QApplication.processEvents()
        assert btn.artifact_badge_count == 0
        assert content.artifact_section.isHidden()
    finally:
        theme.set_theme(orig_theme)
        window.conversation.history = orig_history
        content._artifacts_user_toggled = orig_user_toggled
        content.set_section_enabled("artifacts", orig_enabled)
        ctrl.close_panel()
        store.refresh(force=True)
        QApplication.processEvents()

