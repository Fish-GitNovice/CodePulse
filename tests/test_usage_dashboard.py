"""Unit and desktop UI tests for PowerTools token usage, health, cost, and speed analytics."""
from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import Path

from PySide6.QtCore import Qt, QThreadPool
from PySide6.QtTest import QTest

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.usage_stats import (
    HEATMAP_DAYS,
    HEATMAP_SLOTS,
    collect_usage_dataset,
    estimate_event_cost_usd,
    format_cost_usd,
    format_tokens_compact,
    format_usage_summary_text,
    scan_usage_dataset,
    summarize_usage,
)
from test_desktop_redesign import app, settle, window  # noqa: F401


def _write_requests(session_dir: Path, records: list[dict]) -> None:
    session_dir.mkdir(parents=True, exist_ok=True)
    with (session_dir / "requests.jsonl").open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def test_collect_and_summarize_usage_across_projects_and_fallbacks(tmp_path):
    now = datetime(2026, 12, 18, 14, 0, 0)
    today_ts = now.timestamp()
    three_days_ago_ts = (now - timedelta(days=3)).timestamp()
    forty_days_ago_ts = (now - timedelta(days=40)).timestamp()

    proj_a = tmp_path / "alpha"
    proj_b = tmp_path / "beta"

    # Session 1: requests.jsonl with input_includes_cache=True + reasoning + request_error
    sess1_dir = proj_a / ".codepulse" / "sessions" / "desktop" / "sess-1"
    _write_requests(
        sess1_dir,
        [
            {"event": "startup", "time": today_ts},
            {
                "event": "response",
                "time": today_ts,
                "model": "claude-opus-4-7",
                "provider": "anthropic",
                "input_tokens": 10000,
                "output_tokens": 2000,
                "cache_read": 6000,
                "cache_write": 1000,
                "input_includes_cache": True,
                "usage_available": True,
                "reasoning_tokens": 400,
                "elapsed_ms": 4000,
            },
            {
                "event": "request_error",
                "time": today_ts - 60,
                "model": "claude-opus-4-7",
                "provider": "anthropic",
                "error_type": "TimeoutError",
                "elapsed_ms": 1200,
            },
            {
                "event": "response",
                "time": three_days_ago_ts,
                "model": "deepseek-chat",
                "provider": "deepseek",
                "input_tokens": 3000,
                "output_tokens": 1000,
                "cache_read": 2000,
                "cache_write": 0,
                "input_includes_cache": False,
                "usage_available": True,
                "elapsed_ms": 5000,
            },
        ],
    )
    (sess1_dir / "title.json").write_text(json.dumps({"title": "构建用量统计面板"}, ensure_ascii=False), encoding="utf-8")

    # Session 2: older session with only usage.json fallback (40 days ago)
    sess_old = proj_b / ".codepulse" / "sessions" / "desktop" / "sess-old"
    sess_old.mkdir(parents=True, exist_ok=True)
    (sess_old / "usage.json").write_text(
        json.dumps({"usage": [5000, 1500, 2000, 0], "last_input": 5000}),
        encoding="utf-8",
    )
    (sess_old / "conversation.jsonl").write_text(
        json.dumps({"model": "gpt-5", "provider": "openai", "updated_at": forty_days_ago_ts}) + "\n",
        encoding="utf-8",
    )

    dataset = collect_usage_dataset([(proj_a, "Alpha"), (proj_b, "Beta")], now=today_ts)
    assert dataset.today_tokens == 12000  # 3000 fresh + 2000 out + 7000 cached
    assert dataset.week_tokens == 18000   # + 3000 fresh + 1000 out + 2000 cached
    assert dataset.all_tokens == 24500    # + 3000 fresh + 1500 out + 2000 cached (from usage.json)
    assert dataset.active_days_total == 3
    assert dataset.current_streak == 1
    assert dataset.longest_streak == 1

    week = summarize_usage(dataset, "week", now=today_ts)
    assert week.total_tokens == 18000
    assert week.input_tokens == 6000
    assert week.output_tokens == 3000
    assert week.cached_tokens == 9000
    assert week.reasoning_tokens == 400
    assert week.avg_elapsed_ms == 4500.0
    assert abs(week.cache_hit_rate - 9000 / 15000) < 1e-6
    assert week.requests == 3
    assert week.success_requests == 2
    assert week.error_requests == 1
    assert week.priced_requests == 2
    assert week.total_cost_usd > 0
    assert week.sessions == 1
    assert len(week.heatmap_dates) == HEATMAP_DAYS
    assert len(week.heatmap_grid) == HEATMAP_SLOTS
    assert len(week.model_health) == 2
    assert week.model_health[0].display_name == "claude-opus-4-7"
    assert abs(week.model_health[0].success_rate - 0.5) < 1e-6

    opus = week.models[0]
    assert opus.model == "claude-opus-4-7"
    assert abs(opus.avg_tok_per_sec - 500.0) < 1e-6
    assert abs(opus.peak_tok_per_sec - 500.0) < 1e-6
    assert opus.error_requests == 1

    # Day range uses hourly trend buckets
    day_view = summarize_usage(dataset, "day", now=today_ts)
    assert day_view.total_tokens == 12000
    assert day_view.trend_is_hourly is True
    assert len(day_view.trend_days) == 24

    # Custom range <= 48h filters by exact timestamp
    custom_short = summarize_usage(
        dataset,
        "custom",
        now=today_ts,
        start_ts=(now - timedelta(hours=2)).timestamp(),
        end_ts=(now + timedelta(hours=1)).timestamp(),
    )
    assert custom_short.total_tokens == 12000
    assert custom_short.trend_is_hourly is True

    # Custom range > 48h filters accurately
    custom_mid = summarize_usage(
        dataset,
        "custom",
        now=today_ts,
        start_ts=(now - timedelta(days=5)).timestamp(),
        end_ts=(now - timedelta(days=1)).timestamp(),
    )
    assert custom_mid.total_tokens == 6000
    assert custom_mid.trend_is_hourly is False
    assert custom_mid.models[0].model == "deepseek-chat"

    all_view = summarize_usage(dataset, "all", now=today_ts)
    assert all_view.total_tokens == 24500
    assert len(all_view.projects) == 2
    assert all_view.projects[0].project_name == "Alpha"
    assert len(all_view.projects[0].daily_tokens) == HEATMAP_DAYS

    assert estimate_event_cost_usd("unknown-local-model", 1000, 500, 0) is None
    assert format_cost_usd(None) == "-"
    summary_text = format_usage_summary_text(dataset, week)
    assert "18,000" in summary_text
    assert "claude-opus-4-7" in summary_text

    assert format_tokens_compact(950) == "950"
    assert format_tokens_compact(12_400) == "12.4K"
    assert format_tokens_compact(3_250_000) == "3.25M"


def test_usage_rail_button_opens_dashboard_and_switches_ranges(window):
    now = datetime.now()
    now_ts = now.timestamp()
    _write_requests(
        window.project / ".codepulse" / "sessions" / "desktop" / "u-sess-1",
        [
            {
                "event": "response",
                "time": now_ts,
                "model": "deepseek-chat",
                "provider": "deepseek",
                "input_tokens": 8000,
                "output_tokens": 1200,
                "cache_read": 5000,
                "cache_write": 0,
                "input_includes_cache": True,
                "usage_available": True,
                "reasoning_tokens": 300,
                "elapsed_ms": 2400,
            }
        ],
    )
    _write_requests(
        window.project / ".codepulse" / "sessions" / "desktop" / "u-sess-old",
        [
            {
                "event": "response",
                "time": (now - timedelta(days=10)).timestamp(),
                "model": "deepseek-v4.1-flash-1017-very-long-model-name",
                "provider": "deepseek",
                "input_tokens": 114_000_000,
                "output_tokens": 2_000_000,
                "cache_read": 90_000_000,
                "cache_write": 0,
                "input_includes_cache": True,
                "usage_available": True,
                "elapsed_ms": 12000,
            },
            {
                "event": "request_error",
                "time": (now - timedelta(days=10)).timestamp() - 30,
                "model": "deepseek-v4.1-flash-1017-very-long-model-name",
                "provider": "deepseek",
                "error_type": "TimeoutError",
            },
            {
                "event": "response",
                "time": (now - timedelta(days=15)).timestamp(),
                "model": "claude-opus-4-7-20261201",
                "provider": "anthropic",
                "input_tokens": 20_000_000,
                "output_tokens": 1_000_000,
                "cache_read": 15_000_000,
                "cache_write": 0,
                "input_includes_cache": True,
                "usage_available": True,
                "elapsed_ms": 8000,
            },
        ],
    )

    rail = window.left_rail
    assert rail.isAncestorOf(window.usage_button)
    QTest.mouseClick(rail.usage_button, Qt.MouseButton.LeftButton)
    QThreadPool.globalInstance().waitForDone(3000)
    settle(window)

    page = window._usage_page
    assert page is not None
    assert window._usage_active
    assert window.main_stack.currentWidget() is page
    assert window.destination_title.text() == "用量统计"
    assert rail.usage_button.isChecked()
    assert not window.file_workspace.toggle_button.isVisible()
    bar_img = window.topbar.grab().toImage()
    assert bar_img.pixelColor(round(50 * bar_img.devicePixelRatio()), bar_img.height() - 1) == theme.token_color("topbar")
    assert page.range_dropdown_btn.text() == "全部时间"

    # Switch ranges and verify locked KPI & donut geometries stay stable
    page.set_range("day")
    settle(window)
    assert page.kpi_tokens.value_label.text() == format_tokens_compact(9200)
    assert page.range_dropdown_btn.text() == "今天"
    assert not page.custom_date_btn.isVisible()

    baseline_geoms = None
    for key in ("all", "day", "last_24h", "yesterday", "this_week", "this_month", "last_30d"):
        page.set_range(key)
        settle(window)
        assert page._range_key == key
        assert page.inner.width() <= page.scroll.viewport().width()
        current_geoms = (
            page.kpi_requests.geometry(),
            page.kpi_tokens.geometry(),
            page.kpi_cost.geometry(),
            page.heatmap_card.geometry(),
            page.token_dist_card.size(),
            page.cost_dist_card.size(),
        )
        if baseline_geoms is None:
            baseline_geoms = current_geoms
        else:
            assert current_geoms == baseline_geoms, f"range={key} shifted card geometry"

    # Range dropdown opens PowerTools menu; selecting '自定义' reveals clock date pill + single-month calendar
    page.range_dropdown_btn.click()
    settle(window)
    assert page.range_menu.isVisible()
    assert page.range_dropdown_btn._open
    assert set(page.range_menu.buttons.keys()) == {
        "day", "last_24h", "yesterday", "this_week", "this_month", "last_30d", "all", "custom"
    }
    page.range_menu.buttons["custom"].click()
    QTest.qWait(40)
    settle(window)
    assert not page.range_menu.isVisible()
    assert page._range_key == "custom"
    assert page.range_dropdown_btn.text() == "自定义"
    assert page.custom_date_btn.isVisible()
    assert page.custom_popover.isVisible()
    assert page.custom_date_btn._open

    # Clicking year & month pills inside single-month calendar switches inline grid without closing popover
    cal = page.custom_popover.calendar
    QTest.mouseClick(cal, Qt.MouseButton.LeftButton, pos=cal._month_rect.center().toPoint())
    settle(window)
    assert page.custom_popover.isVisible()
    assert cal._picker_mode == "month"
    QTest.mouseClick(cal, Qt.MouseButton.LeftButton, pos=cal._year_rect.center().toPoint())
    settle(window)
    assert cal._picker_mode == "year"
    QTest.mouseClick(cal, Qt.MouseButton.LeftButton, pos=cal._year_rect.center().toPoint())
    settle(window)
    assert cal._picker_mode == ""

    # Selecting dates in single-month calendar live-updates custom_date_btn & KPI totals
    d_start = (now - timedelta(days=12)).date()
    d_end = (now - timedelta(days=8)).date()
    cal.set_range(d_start, d_start)
    settle(window)
    start_rect = next(r for r, d in cal._day_rects if d == d_start)
    QTest.mouseClick(cal, Qt.MouseButton.LeftButton, pos=start_rect.center().toPoint())
    settle(window)
    end_rect = next(r for r, d in cal._day_rects if d == d_end)
    QTest.mouseClick(cal, Qt.MouseButton.LeftButton, pos=end_rect.center().toPoint())
    settle(window)
    assert page.custom_date_btn.text() == f"{d_start.strftime('%Y/%m/%d')} - {d_end.strftime('%Y/%m/%d')}"
    assert page.kpi_tokens.value_label.text() == format_tokens_compact(116_000_000)
    page.custom_popover.close()
    settle(window)
    assert not page.custom_popover.isVisible()
    assert not page.custom_date_btn._open

    # Heatmap & Project metric toggles switch cleanly
    for metric in ("requests", "cost", "tokens"):
        page.hm_buttons[metric].click()
        page.proj_buttons[metric].click()
        settle(window)
        assert page._heatmap_metric == metric
        assert page._project_metric == metric

    # Fullscreen / wide-screen check: expands past 900px and shows full model names without eliding
    from PySide6.QtGui import QFontMetricsF
    from codepulse.desktop.shell.desktop_usage import _ElidedLabel
    from codepulse.desktop.theme.desktop_typography import ui_px
    from codepulse.desktop.theme.desktop_ui import ui_font

    page.set_range("all")
    window.resize(1536, 864)
    settle(window)
    assert page.inner.width() > 1100
    for container in (page.token_dist_card, page.cost_dist_card, page.table_inner):
        labels = [lbl for lbl in container.findChildren(_ElidedLabel) if lbl.full_text() == "deepseek-v4.1-flash-1017-very-long-model-name"]
        assert labels, f"expected long model label in {container}"
        for lbl in labels:
            assert lbl.text() == lbl.full_text()
    ht_fm = QFontMetricsF(ui_font(12, 400))
    ht_w = float(page.health_timeline.width())
    ht_min_grid = max(float(ui_px(150)), ht_w * 0.34)
    ht_max_w = max(float(ui_px(140)), min(float(ui_px(340)), ht_w - ht_min_grid - float(ui_px(38)) - float(ui_px(18))))
    assert ht_fm.horizontalAdvance("deepseek-v4.1-flash-1017-very-long-model-name") + 6.0 <= ht_max_w

    # Wide mode check: 3-column KPI, 2x2 middle grid, side-by-side project card
    window.resize(1320, 900)
    settle(window)
    assert page._layout_mode == (False, False, False)
    assert not page.kpi_requests._compact
    assert page.kpi_requests.y() == page.kpi_tokens.y() == page.kpi_cost.y()
    assert page.heatmap_card.y() == page.health_card.y()
    assert page.proj_donut_holder.x() < page.proj_list_holder.x()

    # Narrow window width check (~1020px window / ~760px canvas): responsive PowerTools stacking
    window.resize(1020, 820)
    settle(window)
    assert page._layout_mode == (True, True, True)
    assert page.kpi_requests._compact
    assert page.kpi_requests.y() < page.kpi_tokens.y() < page.kpi_cost.y()
    assert page.heatmap_card.y() < page.health_card.y() < page.token_dist_card.y() < page.cost_dist_card.y()
    assert page.proj_donut_holder.y() < page.proj_list_holder.y()
    assert page.scroll.widget().width() <= page.scroll.viewport().width()
    assert page.table_hscroll.horizontalScrollBar().maximum() > 0

    # Extra-narrow window check: still never overflows horizontally
    window.resize(920, 760)
    settle(window)
    assert page.scroll.widget().width() <= page.scroll.viewport().width()

    # Theme switch repaints cleanly
    for mode in (theme.DARK, theme.LIGHT):
        window.apply_theme(mode)
        settle(window)
        assert page.isVisible()

    # Color dots in legends, project rows, and model table align to label optical center
    from PySide6.QtGui import QFontMetricsF
    from codepulse.desktop.shell.desktop_usage import _ColorDot

    dots = page.findChildren(_ColorDot)
    assert dots, "expected _ColorDot widgets in usage dashboard"
    for dot in dots:
        assert dot._ref is not None
        fm = QFontMetricsF(dot._ref.font())
        dy = float(dot._ref.y() - dot.y()) if dot._ref.parentWidget() is dot.parentWidget() else 0.0
        baseline = dy + (float(dot._ref.height()) + fm.ascent() - fm.descent()) / 2.0
        cap_mid = baseline - fm.capHeight() / 2.0
        x_mid = baseline - fm.xHeight() / 2.0
        cy = dot._dot_center_y()
        assert min(cap_mid, x_mid) - 0.5 <= cy <= max(cap_mid, x_mid) + 0.5

    # Clicking usage button again toggles back to chat
    QTest.mouseClick(rail.usage_button, Qt.MouseButton.LeftButton)
    settle(window)
    assert not window._usage_active
    assert window.main_stack.currentWidget() is window.chat_panel
    assert not rail.usage_button.isChecked()


def test_usage_deep_audit_regressions(tmp_path):
    now = datetime(2026, 12, 18, 14, 0, 0)
    today_ts = now.timestamp()
    thirty_five_days_ago_ts = (now - timedelta(days=35)).timestamp()

    proj_err_only = tmp_path / "err_only"
    proj_anth = tmp_path / "anth_legacy"

    # Project with both an old error (>29 days ago) and a recent error-only session
    _write_requests(
        proj_err_only / ".codepulse" / "sessions" / "desktop" / "s-err",
        [
            {
                "event": "request_error",
                "time": today_ts - 60,
                "model": "claude-opus-4-7",
                "provider": "anthropic",
                "error_type": "TimeoutError",
            },
            {
                "event": "request_error",
                "time": thirty_five_days_ago_ts,
                "model": "claude-opus-4-7",
                "provider": "anthropic",
                "error_type": "TimeoutError",
            },
            {
                "event": "response",
                "time": today_ts,
                "model": "claude-opus-4-7",
                "provider": "anthropic",
                "input_tokens": 1000,
                "output_tokens": 200,
                "cache_read": 0,
                "cache_write": 0,
                "input_includes_cache": False,
                "usage_available": True,
            },
        ],
    )

    # Legacy Anthropic session with usage.json only (input_tokens does NOT include cache)
    anth_dir = proj_anth / ".codepulse" / "sessions" / "desktop" / "s-anth"
    anth_dir.mkdir(parents=True, exist_ok=True)
    (anth_dir / "usage.json").write_text(
        json.dumps({"usage": [5000, 1000, 2000, 500], "last_input": 5000}),
        encoding="utf-8",
    )
    (anth_dir / "conversation.jsonl").write_text(
        json.dumps({"model": "claude-sonnet-4-6", "provider": "anthropic", "updated_at": today_ts}) + "\n",
        encoding="utf-8",
    )

    ds = collect_usage_dataset([(proj_err_only, "ErrProj"), (proj_anth, "AnthProj")], now=today_ts)
    all_sum = summarize_usage(ds, "all", now=today_ts)

    # Error requests must be included in project requests & daily/trend requests
    assert all_sum.requests == 4
    assert all_sum.error_requests == 2
    assert sum(p.requests for p in all_sum.projects) == all_sum.requests
    assert sum(d.requests for d in all_sum.daily) == all_sum.requests

    day_sum = summarize_usage(ds, "day", now=today_ts)
    assert sum(p.requests for p in day_sum.projects) == day_sum.requests
    assert sum(h.requests for h in day_sum.trend_days) == day_sum.requests

    # ModelHealthRow.success_rate reflects full range (1 ok / 3 total for claude-opus-4-7), not just 29-day window
    opus_health = next(h for h in all_sum.model_health if h.model == "claude-opus-4-7")
    assert opus_health.total_requests == 3
    assert abs(opus_health.success_rate - (1.0 / 3.0)) < 1e-6

    # Anthropic legacy usage.json does not subtract cache from input_tokens
    sonnet = next(m for m in all_sum.models if m.model == "claude-sonnet-4-6")
    assert sonnet.input_tokens == 5000
    assert sonnet.cached_tokens == 2500
    assert sonnet.output_tokens == 1000

    # Model pricing does not false-match "o1"/"o3" inside unrelated words
    assert estimate_event_cost_usd("custom-pro1-model", 1000, 500, 0) is None
    assert estimate_event_cost_usd("local-foo3", 1000, 500, 0) is None
    assert estimate_event_cost_usd("o3-mini", 1000, 500, 0) is not None


def test_usage_ui_hover_empty_safety_and_multi_project_donut(window):
    from PySide6.QtCore import QEvent, QPointF
    from PySide6.QtGui import QHoverEvent, QMouseEvent
    from codepulse.desktop.shell.desktop_usage import BlueUsageHeatmap, ModelHealthTimeline, UsagePage, _ProjectRowCard
    from codepulse.desktop.theme.desktop_scaling import apply_font_size
    from codepulse.usage_stats import ProjectUsageRow, UsageDataset, UsageSummary

    page = UsagePage(window)
    page.resize(1100, 820)
    page.show()
    settle(window)

    # Empty heatmap & health timeline must not raise IndexError on mouseMove
    hm: BlueUsageHeatmap = page.heatmap
    hm.repaint()
    ev_move = QMouseEvent(
        QEvent.Type.MouseMove,
        QPointF(hm.width() / 2.0, hm.height() / 2.0),
        hm.mapToGlobal(QPointF(hm.width() / 2.0, hm.height() / 2.0)),
        Qt.MouseButton.NoButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    hm.mouseMoveEvent(ev_move)

    ht: ModelHealthTimeline = page.health_timeline
    ht.set_rows(())
    ht.mouseMoveEvent(ev_move)

    # _PillSegmentButton uses event-driven hover & preserves height under font scaling
    req_btn = page.hm_buttons["requests"]
    assert not req_btn._hovered
    QTest.mouseClick(req_btn, Qt.MouseButton.LeftButton)
    settle(window)
    assert page._heatmap_metric == "requests"
    assert req_btn.isChecked()
    # HoverEnter / HoverLeave updates _hovered reliably
    app_inst = req_btn.window().windowHandle()
    _ = app_inst
    from PySide6.QtWidgets import QApplication
    QApplication.sendEvent(
        req_btn,
        QHoverEvent(QEvent.Type.HoverEnter, QPointF(8, 8), QPointF(-4, -4)),
    )
    assert req_btn._hovered
    QApplication.sendEvent(
        req_btn,
        QHoverEvent(QEvent.Type.HoverLeave, QPointF(-4, -4), QPointF(8, 8)),
    )
    assert not req_btn._hovered

    # Font scale change keeps _PillSegmentButton inside _SegmentedTrack bounds
    apply_font_size(window, 18)
    settle(window)
    assert req_btn.height() <= page.hm_track.height()
    apply_font_size(window, 14)
    settle(window)

    # >5 projects adds "其他" segment to project donut & long project name does not overflow row card
    dates = tuple(f"2026-12-{i:02d}" for i in range(1, 30))
    projects = tuple(
        ProjectUsageRow(
            project_path=f"/tmp/p{i}",
            project_name=f"VeryLongWorkspaceNameForProjectNumber_{i}_ThatShouldElideCleanly",
            total_tokens=1000 * (10 - i),
            input_tokens=600 * (10 - i),
            output_tokens=400 * (10 - i),
            cached_tokens=0,
            reasoning_tokens=0,
            requests=10 - i,
            sessions=1,
            share=0.1,
            daily_tokens=tuple(0 for _ in dates),
            daily_requests=tuple(0 for _ in dates),
            daily_cost=tuple(0.0 for _ in dates),
        )
        for i in range(7)
    )
    summary = UsageSummary(
        range_key="all",
        total_tokens=sum(p.total_tokens for p in projects),
        input_tokens=sum(p.input_tokens for p in projects),
        output_tokens=sum(p.output_tokens for p in projects),
        cached_tokens=0,
        reasoning_tokens=0,
        cache_hit_rate=0.0,
        requests=sum(p.requests for p in projects),
        sessions=7,
        active_days=1,
        avg_daily_tokens=1000,
        avg_elapsed_ms=100.0,
        models=(),
        daily=(),
        trend_days=(),
        trend_is_hourly=False,
        projects=projects,
        top_sessions=(),
        heatmap_dates=dates,
    )
    page._dataset = UsageDataset((), 0.0, 0, 0, 0, 0, 1, 1, 1, "2026-12-01", {}, {})
    page._summary = summary
    page._render_projects(summary)
    settle(window)
    assert any(lbl == "其他" for _v, _c, lbl in page.project_donut._segments)
    cards = page.project_card.findChildren(_ProjectRowCard)
    assert len(cards) == 5
    for card in cards:
        assert card.width() <= page.proj_list_holder.width() + 2
    page.close()


def test_usage_scan_fingerprint_cache_and_cancellation(tmp_path, monkeypatch):
    import threading
    from codepulse import usage_stats

    now_ts = datetime(2026, 12, 18, 15, 0, 0).timestamp()
    proj = tmp_path / "proj"
    s1 = proj / ".codepulse" / "sessions" / "desktop" / "s1"
    s2 = proj / ".codepulse" / "sessions" / "desktop" / "s2"
    _write_requests(
        s1,
        [
            {
                "event": "response",
                "time": now_ts,
                "model": "gpt-5",
                "provider": "openai",
                "input_tokens": 100,
                "output_tokens": 50,
                "cache_read": 0,
                "cache_write": 0,
            }
        ],
    )
    _write_requests(
        s2,
        [
            {
                "event": "response",
                "time": now_ts,
                "model": "gpt-5",
                "provider": "openai",
                "input_tokens": 200,
                "output_tokens": 100,
                "cache_read": 0,
                "cache_write": 0,
            }
        ],
    )

    res1 = scan_usage_dataset([(proj, "Proj")], now=now_ts)
    assert res1 is not None and res1.changed is True
    assert res1.dataset.all_tokens == 450

    scanned_dirs: list[str] = []
    orig_scan = usage_stats._scan_session

    def tracked_scan(session_dir, project_path, project_name, **kwargs):
        scanned_dirs.append(session_dir.name)
        return orig_scan(session_dir, project_path, project_name, **kwargs)

    monkeypatch.setattr(usage_stats, "_scan_session", tracked_scan)

    # Unchanged fingerprint reuses dataset with zero file reads
    res2 = scan_usage_dataset(
        [(proj, "Proj")],
        cached_dataset=res1.dataset,
        cached_fingerprint=res1.fingerprint,
        session_cache=res1.session_cache,
        now=now_ts,
    )
    assert res2 is not None and res2.changed is False
    assert res2.dataset is res1.dataset
    assert scanned_dirs == []

    # Modifying only s1 rescans s1 while reusing s2 from session_cache
    _write_requests(
        s1,
        [
            {
                "event": "response",
                "time": now_ts,
                "model": "gpt-5",
                "provider": "openai",
                "input_tokens": 100,
                "output_tokens": 50,
                "cache_read": 0,
                "cache_write": 0,
            },
            {
                "event": "response",
                "time": now_ts + 1,
                "model": "gpt-5",
                "provider": "openai",
                "input_tokens": 300,
                "output_tokens": 50,
                "cache_read": 0,
                "cache_write": 0,
            },
        ],
    )
    res3 = scan_usage_dataset(
        [(proj, "Proj")],
        cached_dataset=res2.dataset,
        cached_fingerprint=res2.fingerprint,
        session_cache=res2.session_cache,
        now=now_ts,
    )
    assert res3 is not None and res3.changed is True
    assert scanned_dirs == ["s1"]
    assert res3.dataset.all_tokens == 800

    # Pre-cancelled event aborts without scanning
    ev = threading.Event()
    ev.set()
    assert scan_usage_dataset([(proj, "Proj")], now=now_ts, cancelled=ev) is None


def test_usage_page_skips_hidden_refresh_and_caches_summary(window, monkeypatch):
    from codepulse import usage_stats
    from codepulse.desktop.shell import desktop_usage

    now_ts = datetime.now().timestamp()
    _write_requests(
        window.project / ".codepulse" / "sessions" / "desktop" / "u-cache",
        [
            {
                "event": "response",
                "time": now_ts,
                "model": "deepseek-chat",
                "provider": "deepseek",
                "input_tokens": 1200,
                "output_tokens": 300,
                "cache_read": 0,
                "cache_write": 0,
            }
        ],
    )

    QTest.mouseClick(window.left_rail.usage_button, Qt.MouseButton.LeftButton)
    QThreadPool.globalInstance().waitForDone(3000)
    settle(window)
    page = window._usage_page
    assert page is not None and not page.isHidden()

    summary_calls: list[str] = []
    orig_summarize = desktop_usage.summarize_usage

    def tracked_summarize(ds, range_key="all", **kwargs):
        summary_calls.append(range_key)
        return orig_summarize(ds, range_key, **kwargs)

    monkeypatch.setattr(desktop_usage, "summarize_usage", tracked_summarize)

    page.set_range("day")
    page.set_range("all")
    page.set_range("day")
    assert summary_calls == ["day"]  # "all" already cached from initial render; second "day" hits cache

    # Switching back to chat hides the page and blocks background scans while hidden
    QTest.mouseClick(window.left_rail.usage_button, Qt.MouseButton.LeftButton)
    settle(window)
    assert page.isHidden()
    page.refresh()
    assert not page._jobs and not page._loading

    # Re-opening with unchanged files skips re-parsing sessions
    scanned: list[str] = []
    orig_scan = usage_stats._scan_session

    def tracked_scan(session_dir, project_path, project_name, **kwargs):
        scanned.append(session_dir.name)
        return orig_scan(session_dir, project_path, project_name, **kwargs)

    monkeypatch.setattr(usage_stats, "_scan_session", tracked_scan)
    QTest.mouseClick(window.left_rail.usage_button, Qt.MouseButton.LeftButton)
    QThreadPool.globalInstance().waitForDone(3000)
    settle(window)
    assert scanned == []


def test_usage_snapshot_roundtrip_and_filtering(tmp_path):
    from codepulse.usage_stats import load_usage_snapshot, save_usage_snapshot

    now = datetime(2026, 12, 19, 12, 0, 0)
    today_ts = now.timestamp()
    yday_ts = (now - timedelta(days=1)).timestamp()
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    _write_requests(
        proj_a / ".codepulse" / "sessions" / "desktop" / "s1",
        [{
            "event": "response",
            "time": today_ts,
            "model": "gpt-5",
            "provider": "openai",
            "input_tokens": 1000,
            "output_tokens": 200,
            "cache_read": 300,
            "cache_write": 0,
        }],
    )
    _write_requests(
        proj_b / ".codepulse" / "sessions" / "desktop" / "s2",
        [{
            "event": "response",
            "time": yday_ts,
            "model": "deepseek-chat",
            "provider": "deepseek",
            "input_tokens": 500,
            "output_tokens": 100,
            "cache_read": 0,
            "cache_write": 0,
        }],
    )
    ds = collect_usage_dataset([(proj_a, "Alpha"), (proj_b, "Beta")], now=today_ts)
    snap_file = tmp_path / "usage_snapshot.json"
    assert load_usage_snapshot(snap_file) is None

    save_usage_snapshot(snap_file, ds)
    restored = load_usage_snapshot(snap_file, now=today_ts)
    assert restored is not None
    assert restored.all_tokens == ds.all_tokens
    assert restored.today_tokens == 1500
    assert restored.active_days_total == 2
    assert restored.current_streak == 2

    # Filtering by allowed_projects drops removed workspaces
    only_a = load_usage_snapshot(snap_file, allowed_projects=[proj_a], now=today_ts)
    assert only_a is not None
    assert only_a.all_tokens == 1500
    assert len(only_a.events) == 1

    # Advancing `now` recomputes today/streak accurately
    next_day = (now + timedelta(days=1)).timestamp()
    rolled = load_usage_snapshot(snap_file, now=next_day)
    assert rolled is not None
    assert rolled.today_tokens == 0
    assert rolled.current_streak == 2

    # Corrupt file returns None safely
    snap_file.write_text("{not valid json", encoding="utf-8")
    assert load_usage_snapshot(snap_file) is None


def test_usage_page_first_open_loading_state_and_snapshot_instant_render(window, tmp_path, monkeypatch):
    from codepulse.desktop.shell import desktop_usage
    from codepulse.usage_stats import save_usage_snapshot

    # Without snapshot, initial state shows clear loading indicators instead of "0" / empty state
    monkeypatch.setattr(desktop_usage, "_snapshot_path", lambda: None)
    empty_page = desktop_usage.UsagePage(window)
    assert empty_page._dataset is None
    assert empty_page.kpi_requests.value_label.text() == "—"
    assert empty_page.kpi_tokens.value_label.text() == "—"
    assert empty_page.kpi_cost.value_label.text() == "—"
    assert empty_page.health_timeline._loading is True
    assert empty_page.table_container.count() >= 2  # header + rule + loading row
    empty_page._on_job_completed(("usage", empty_page._ticket, None, "boom"))
    assert empty_page.health_timeline._loading is False
    empty_page.close()

    # With snapshot, first construction renders real cached metrics immediately before background scan
    now_ts = datetime.now().timestamp()
    _write_requests(
        window.project / ".codepulse" / "sessions" / "desktop" / "u-snap",
        [{
            "event": "response",
            "time": now_ts,
            "model": "deepseek-chat",
            "provider": "deepseek",
            "input_tokens": 4200,
            "output_tokens": 800,
            "cache_read": 0,
            "cache_write": 0,
        }],
    )
    snap_file = tmp_path / "usage_snapshot.json"
    ds = collect_usage_dataset(desktop_usage.collect_usage_projects(window), now=now_ts)
    save_usage_snapshot(snap_file, ds)
    monkeypatch.setattr(desktop_usage, "_snapshot_path", lambda: snap_file)

    snap_page = desktop_usage.UsagePage(window)
    assert snap_page._dataset is not None
    assert snap_page._dataset_fingerprint is None  # still refreshes fresh fingerprint in background
    assert snap_page.kpi_tokens.value_label.text() == format_tokens_compact(5000)
    assert snap_page.health_timeline._loading is False
    snap_page.close()


def test_usage_model_table_has_no_blank_bottom_strip(app):
    """模型表无横向滚动条时底缘应紧贴最后一行与 1px 卡片边框，且悬停圆角随滚动条切换。"""
    from codepulse.desktop.shell.desktop_usage import UsagePage
    from codepulse.desktop.theme import desktop_scaling
    from codepulse.usage_stats import ModelUsageRow, UsageSummary

    try:
        for font_size in (14, 18):
            desktop_scaling.apply_font_size(None, font_size)
            page = UsagePage(None)
            page.refresh = lambda *a, **k: None
            page.resize(1200, 900)
            page.show()
            row_data = ModelUsageRow(
                model="qwen3.8-max", display_name="qwen3.8-max",
                total_tokens=0, input_tokens=0, output_tokens=0,
                cached_tokens=0, reasoning_tokens=0, requests=1, share=1.0,
            )
            summary = UsageSummary(
                range_key="7d", total_tokens=0, input_tokens=0, output_tokens=0,
                cached_tokens=0, reasoning_tokens=0, cache_hit_rate=0.0,
                requests=1, sessions=1, active_days=1, avg_daily_tokens=0,
                avg_elapsed_ms=0.0, models=(row_data,), daily=(),
                trend_days=(), trend_is_hourly=False, projects=(), top_sessions=(),
            )
            page._summary = summary
            page._render_model_table(summary)
            app.processEvents()
            page._sync_table_scroll_height()
            app.processEvents()
            last = page._last_table_row
            assert last is not None
            gap = page.table_card.height() - (page.table_hscroll.y() + last.y() + last.height())
            assert gap == 1, (font_size, gap)
            assert last._round_bottom is True

            if font_size == 18:
                page.resize(900, 900)
                app.processEvents()
                page._sync_table_scroll_height()
                app.processEvents()
                assert page.table_hscroll.horizontalScrollBar().isVisible()
                assert last._round_bottom is False
            page.close()
    finally:
        desktop_scaling.apply_font_size(None, 14)
