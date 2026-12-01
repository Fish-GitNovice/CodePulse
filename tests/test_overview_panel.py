"""任务概览面板（Overview Panel）端到端测试：后端可观测链路 + 状态中枢 + 双形态 UI。"""
from __future__ import annotations

import asyncio
import time

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse.agent import Agent, Event
from codepulse.agent.plan import PlanDoc, PlanStore, Step
from codepulse.agent_events import ToolEvent, ToolPhase
from codepulse.background import background_scope
from codepulse.conversation import Conversation
from codepulse.desktop.shell.desktop_overview_state import (
    OverviewStore,
    format_elapsed_mmss,
    format_short_model_name,
    format_tool_duration,
)
from codepulse.desktop.workspace.desktop_subagent_detail import SubagentDetail
from codepulse.task import Manager, Status, SubagentSnapshot
from codepulse.tool.base import Result
from test_desktop_glass import qapp, window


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
    assert getattr(q, "codepulse_context_used") == 40_000
    assert getattr(q, "codepulse_context_size") == 160_000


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
    """Single-digit badges stay circular and center glyph ink within 1px vertically/horizontally."""
    from PySide6.QtGui import QColor, QImage
    from codepulse.desktop.shell.desktop_overview_panel import _PillBadge

    badge = _PillBadge("6")
    assert badge.width() == badge.height()
    img = QImage(badge.size(), QImage.Format.Format_ARGB32)
    img.fill(QColor(0, 0, 0, 0))
    badge.render(img)
    bg = img.pixelColor(badge.width() // 2, 1)
    xs, ys = [], []
    for y in range(img.height()):
        for x in range(img.width()):
            c = img.pixelColor(x, y)
            if c.alpha() > 100 and max(abs(c.red() - bg.red()), abs(c.green() - bg.green()), abs(c.blue() - bg.blue())) > 20:
                xs.append(x)
                ys.append(y)
    assert xs and ys
    left_pad, right_pad = min(xs), img.width() - 1 - max(xs)
    top_pad, bottom_pad = min(ys), img.height() - 1 - max(ys)
    assert abs(left_pad - right_pad) <= 1
    assert abs(top_pad - bottom_pad) <= 1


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

    arow = _ArtifactItemRow(ArtifactItem("a/b.py", "report.docx", "a/b.py"), lambda _: None)
    _check_row(arow, [(arow.icon_label, 25), (arow.name_label, 25)])

    prow = _PlanStepRow(PlanStepItem("清理缓存逻辑", "in_progress"))
    _check_row(prow, [(prow.indicator, 20), (prow.text_label, 25)])

    titem = ToolCallItem("t1", "read", "desktop_overview_panel.py", "ok", 0.0, 120.0)
    trow = _ToolCallRow(titem)
    trow.update_item(titem, has_prev=False, has_next=False, now=0.0)
    _check_row(trow, [(trow.rail, 20), (trow.name_label, 25), (trow.dur_label, 20)])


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

    # 4. 宽屏点击顶栏概览按钮：默认以右侧圆角分栏打开，并立即把对话区与输入卡向左居中让位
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
    plan_bottom = content.plan_header.mapTo(ctrl.floating_card, content.plan_header.rect().bottomLeft()).y()
    card_bottom = ctrl.floating_card.height() - POPUP_MARGIN
    assert 0 <= (card_bottom - plan_bottom) <= 14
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

    # 6. 打开右侧 FileWorkspace 挤压空间时自动让位（不压扁对话区）
    window.resize(940, 720)
    window.file_workspace.set_open(True)
    QApplication.processEvents()
    ctrl.relayout()
    QApplication.processEvents()
    assert not ctrl.is_docked_visible()
    assert ctrl.is_pinned()  # 记住用户钉住偏好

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

        # 2. 实时隐藏快捷区全部三项时，任务进度顶部分隔线应同步隐藏避免孤立横线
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
    from PySide6.QtCore import QSize
    from codepulse.desktop.theme import desktop_theme as theme

    window.show()
    window.resize(1280, 820)
    window._set_chat_mode(True)
    QApplication.processEvents()

    ctrl = window.overview_controller
    content = ctrl.content
    orig_pinned = ctrl.is_pinned()
    orig_dark = theme.is_dark()
    try:
        ctrl.show_floating()
        for mode in ("dark", "light"):
            theme.set_theme(mode)
            content.sync_theme()
            if ctrl.is_pinned():
                ctrl.toggle_pinned()
            QApplication.processEvents()
            btn = content.pin_button
            assert btn.property("pinned") is False
            pm2 = btn.icon().pixmap(QSize(16, 16), 2.0)
            assert pm2.devicePixelRatio() >= 1.5
            assert pm2.width() >= 24

            unpinned_img = btn.grab().toImage()
            unpinned_blue = sum(
                1
                for y in range(unpinned_img.height())
                for x in range(unpinned_img.width())
                if unpinned_img.pixelColor(x, y).blue() > unpinned_img.pixelColor(x, y).red() + 25
            )
            assert unpinned_blue == 0

            ctrl.toggle_pinned()
            QApplication.processEvents()
            assert ctrl.is_docked_visible()
            assert btn.property("pinned") is True
            pinned_img = btn.grab().toImage()
            pinned_blue = sum(
                1
                for y in range(pinned_img.height())
                for x in range(pinned_img.width())
                if pinned_img.pixelColor(x, y).blue() > pinned_img.pixelColor(x, y).red() + 25
            )
            assert pinned_blue >= 20
    finally:
        theme.set_theme("dark" if orig_dark else "light")
        content.sync_theme()
        if ctrl.is_pinned() != orig_pinned:
            ctrl.toggle_pinned()
        ctrl.close_panel()


