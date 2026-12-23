"""Regression tests for cross-model context metering, fixed-overhead accounting, and 0-100% bounds."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent
from PySide6.QtGui import QColor, QFontMetricsF, QImage
from PySide6.QtWidgets import QApplication, QLabel

from codepulse.compact.budget import compaction_threshold, evaluate_context_pressure
from codepulse.config import ProviderConfig
from codepulse.conversation import Conversation
from codepulse.desktop import desktop_glass
from codepulse.desktop.shell import desktop_panels
from codepulse.llm import ToolUseBlock
from codepulse.llm.validator import resolve_context_window_info
from codepulse.tui import view as tui_view


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


def test_evaluate_context_pressure_all_levels():
    assert evaluate_context_pressure(0, 0).level == "normal"
    assert evaluate_context_pressure(20_000, 100_000, 80_000).level == "normal"
    assert evaluate_context_pressure(55_000, 100_000, 80_000).level == "elevated"
    assert evaluate_context_pressure(65_000, 100_000, 80_000).level == "warning"
    p_thresh = evaluate_context_pressure(80_000, 100_000, 80_000)
    assert p_thresh.level == "threshold"
    assert p_thresh.is_over_threshold and not p_thresh.is_overflow

    p_over = evaluate_context_pressure(574_000, 512_000, 415_464)
    assert p_over.level == "overflow"
    assert p_over.is_overflow and p_over.is_over_threshold
    assert p_over.overflow_tokens == 62_000
    assert p_over.clamped_ratio == 1.0


def test_resolve_context_window_info_sources():
    explicit = resolve_context_window_info(300_000, "glm-5.4", "openai-compat")
    assert explicit.tokens == 300_000 and explicit.source == "explicit"

    known = resolve_context_window_info(None, "deepseek-v4.1-flash-1017", "openai-compat")
    assert known.tokens == 1_000_000 and known.source == "known"

    fallback = resolve_context_window_info(None, "glm-5.4", "openai-compat")
    assert fallback.tokens == 128_000 and fallback.source == "default"


def test_conversation_anchor_tracks_source_model_window_and_clears_on_replace():
    conv = Conversation()
    conv.add_user("你好")
    assert conv.anchor_matches("glm-5.4", "zhipu")

    conv.update_usage(
        574_000,
        0,
        model="deepseek-v4.1-flash",
        provider="dashscope",
        window_tokens=1_000_000,
    )
    assert conv._anchor_window_tokens == 1_000_000
    assert conv.anchor_matches("deepseek-v4.1-flash", "dashscope")
    assert not conv.anchor_matches("glm-5.4", "zhipu")

    conv.replace_messages(conv.history)
    assert conv._anchor_model == ""
    assert conv._anchor_provider == ""
    assert conv._anchor_window_tokens == 0
    assert conv.anchor_matches("glm-5.4", "zhipu")


def test_segmented_bar_overflow_normalizes_segments_without_clipping_tail(qapp):
    """超过 100% 时分段条仍按未截断总和归一化，确保末尾分类完整可见。"""
    bar = desktop_panels._SegmentedBar(height=8)
    bar.resize(240, 8)
    try:
        for segs in (
            [(0.95, QColor("#e02424")), (0.10, QColor("#16a34a")), (0.071, QColor("#2563eb"))],
            [(22.0, QColor("#e02424")), (2.0, QColor("#16a34a")), (1.0, QColor("#2563eb"))],
        ):
            bar.set_segments(segs)
            img = QImage(240, 8, QImage.Format.Format_ARGB32_Premultiplied)
            img.fill(QColor("#000000"))
            bar.render(img)
            mid_y = 4
            has_red = has_green = has_blue = False
            for x in range(img.width()):
                c = img.pixelColor(x, mid_y)
                if c.red() > 180 and c.green() < 80 and c.blue() < 80:
                    has_red = True
                elif c.green() > 130 and c.red() < 80 and c.blue() < 100:
                    has_green = True
                elif c.blue() > 180 and c.red() < 80 and c.green() < 120:
                    has_blue = True
            assert (has_red, has_green, has_blue) == (True, True, True), segs
    finally:
        bar.deleteLater()


def test_switching_model_dropdown_keeps_last_turn_context_stable_until_next_turn(qapp, monkeypatch, tmp_path):
    """仅切换模型下拉框不改变上轮实测上下文读数，绝不跳出 112% 或弹出强迫压缩提示。"""
    providers = [
        ProviderConfig("dashscope", "openai-compat", "offline-key", "deepseek-v4.1-flash"),
        ProviderConfig("zhipu", "openai-compat", "offline-key", "glm-5.4", context_window=512_000),
        ProviderConfig("custom", "openai-compat", "offline-key", "small-32k", context_window=32_000),
    ]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    win = desktop_glass.SilverDesktopApp(tmp_path)
    win.show()
    qapp.processEvents()
    try:
        conv = Conversation()
        conv.add_user("请优化整套游戏渲染与碰撞性能。" * 20)
        conv.add_assistant("收到，我先读取源码。", tool_uses=[ToolUseBlock("t1", "read", {"path": "game.html"})])
        conv.add_tool_result("t1", "源码内容" * 80)
        conv.update_usage(
            574_000,
            0,
            model="deepseek-v4.1-flash",
            provider="dashscope",
            window_tokens=1_000_000,
        )
        win.conversation = conv
        win.show_usage = True
        win.cache_read_tokens = 450_000
        win.last_input_tokens = 124_000
        win.live_provider = SimpleNamespace(
            name="dashscope",
            model="deepseek-v4.1-flash",
            _max_output_tokens=131_072,
        )

        win.context_ring.refresh()
        assert win.context_ring.window_tokens == 1_000_000
        assert win.context_ring._percent_text() == "57.4%"

        from codepulse.desktop.chat.desktop_model_picker import ModelSettingsPopup
        picker = ModelSettingsPopup(win.provider_menu)
        picker.set_hovered(2)
        assert picker.heading.text() == "模型"
        assert picker.window_hint.text() == "32K"
        assert "32,000" in picker.window_hint.toolTip()
        assert win.context_ring._percent_text() == "57.4%"
        picker.set_hovered(0)
        assert picker.heading.text() == "模型"
        assert picker.window_hint.text() == "1M"
        assert "1,000,000" in picker.window_hint.toolTip()
        assert "输出预算" in picker.window_hint.toolTip()
        # 目标窗口远小于上次用量也不能在菜单预判，实际请求仍会重新估算。
        assert conv.compactions == 0
        picker.close()

        # 在空闲态切换到 512K 的 GLM-5.4（甚至 32K 模型）：圆环保持上轮 57.4% 稳定不变
        for target_idx, target_win in ((1, 512_000), (2, 32_000)):
            win._provider_changed(target_idx)
            qapp.processEvents()

            ring = win.context_ring
            assert win.live_provider is None
            assert win.context_window == target_win
            assert ring.window_tokens == 1_000_000
            assert ring._percent_text() == "57.4%"
            assert not ring.pressure.is_overflow

        # 切回 GLM-5.4 后点开弹窗：干净展示上轮完整拆解，无「立即压缩」按钮、无多余底部小字
        win._provider_changed(1)
        qapp.processEvents()
        win.context_ring.show_popup()
        popup = win.context_ring.popup
        assert popup.isVisible()
        assert popup.usage.text() == "已使用 57.4%"
        assert popup._fraction.text() == "574K / 1M"
        assert "历史窗口" in popup._title.toolTip()
        assert "上次请求" in popup._model_note.text() and "512K" in popup._model_note.text()
        assert "deepseek-v4.1-flash" in popup._model_note.toolTip()
        assert not hasattr(popup, "_compact_action")
        assert not hasattr(popup, "_notice_box")
        assert popup._cache_bar.isVisible()

        # 固定开销（系统提示、系统工具、技能）绝不随 574k 等比放大到几十万 token
        rows_by_name = {
            row.findChildren(QLabel)[0].text(): row.findChildren(QLabel)[1].text()
            for row in popup._row_widgets
        }
        assert "消息" in rows_by_name
        assert "剩余空间" in rows_by_name
        groups, _ = desktop_panels._context_breakdown_grouped(win, 574_000, 1_000_000)
        tokens_by_name = {name: tok for name, tok, _, _, _ in groups}
        assert tokens_by_name["消息"] > 500_000
        assert tokens_by_name["系统提示"] < 40_000
        assert tokens_by_name["系统工具"] < 40_000
        win.context_ring.hide_popup()

        # 真正发起下一轮并由 GLM-5.4 自动压缩完成返回后，圆环自然切换到 GLM-5.4 的 512K 与真实用量
        conv.replace_messages(conv.history[-2:])
        conv.update_usage(32_000, 800, model="glm-5.4", provider="zhipu", window_tokens=512_000)
        win.context_ring.refresh()
        assert win.context_ring.window_tokens == 512_000
        assert win.context_ring.threshold == compaction_threshold(512_000, 65_536)
        assert win.context_ring._percent_text() == "6.4%"
    finally:
        win.close()
        win.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()


def test_restored_session_from_disk_preserves_stable_meter_across_model_switch(qapp, monkeypatch, tmp_path):
    """冷启动从磁盘恢复历史会话后（无内存 anchor_input），切下拉框同样不发生跳变。"""
    providers = [
        ProviderConfig("dashscope", "openai-compat", "offline-key", "deepseek-v4.1-flash"),
        ProviderConfig("zhipu", "openai-compat", "offline-key", "glm-5.4"),
    ]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    win = desktop_glass.SilverDesktopApp(tmp_path)
    win.show()
    qapp.processEvents()
    try:
        conv = Conversation()
        conv.add_user("历史长会话。" * 100)
        conv.add_assistant("已完成分析。" * 100)
        metadata = SimpleNamespace(model="deepseek-v4.1-flash", provider="dashscope")
        win.conversation = conv
        win.conversation_view._seed_restored_anchor_window(conv, metadata)
        assert conv._anchor_model == "deepseek-v4.1-flash"
        assert conv._anchor_window_tokens == 1_000_000

        win.context_ring.refresh()
        before_pct = win.context_ring._percent_text()
        win._provider_changed(1)
        qapp.processEvents()
        assert win.context_ring.window_tokens == 1_000_000
        assert win.context_ring._percent_text() == before_pct
    finally:
        win.close()
        win.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()


def test_same_model_over_capacity_never_displays_over_100_percent(qapp, monkeypatch, tmp_path):
    """即使在同一模型下出现 used > window（如手动调小同模型窗口），全端百分比严格封顶 100.0%。"""
    providers = [
        ProviderConfig("custom", "openai-compat", "offline-key", "small-32k", context_window=32_000),
    ]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    win = desktop_glass.SilverDesktopApp(tmp_path)
    win.show()
    qapp.processEvents()
    try:
        win.conversation.add_user("超大输入" * 30)
        win.conversation.update_usage(80_000, 0, model="small-32k", provider="custom", window_tokens=32_000)
        win.context_ring.refresh()

        ring = win.context_ring
        assert ring._percent_text() == "100.0%"
        assert ring.ratio() == 1.0

        ring.show_popup()
        popup = ring.popup
        assert popup.usage.text() == "已使用 100.0%"
        assert popup._headroom.text() == "超出窗口 48K"
        assert popup._fraction.text() == "80K / 32K"
        pcts = []
        for row in popup._row_widgets:
            pct_lbl = row.findChildren(QLabel)[-1]
            fm = QFontMetricsF(pct_lbl.font())
            assert pct_lbl.width() >= fm.horizontalAdvance(pct_lbl.text())
            pcts.append(int(round(float(pct_lbl.text().rstrip("%")) * 10)))
        assert sum(pcts) == 1000
        ring.hide_popup()
    finally:
        win.close()
        win.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()


def test_restored_session_prefers_requests_log_over_overwritten_metadata_model(qapp, monkeypatch, tmp_path):
    """即便切换下拉框已把 metadata.model 改写成 glm-5.4，重启恢复仍以 requests.jsonl 的真实执行模型为准。"""
    import json
    from codepulse.session_telemetry import load_session_telemetry

    providers = [
        ProviderConfig("dashscope", "openai-compat", "offline-key", "deepseek-v4.1-flash"),
        ProviderConfig("zhipu", "openai-compat", "offline-key", "glm-5.4"),
    ]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    win = desktop_glass.SilverDesktopApp(tmp_path)
    win.show()
    qapp.processEvents()
    try:
        sess_dir = tmp_path / "fake-session"
        sess_dir.mkdir()
        (sess_dir / "requests.jsonl").write_text(
            json.dumps({
                "version": 1,
                "event": "response",
                "provider": "dashscope",
                "model": "deepseek-v4.1-flash",
                "response_model": "deepseek-v4.1-flash-1017",
                "input_tokens": 570_000,
                "output_tokens": 4_000,
                "cache_read": 450_000,
                "input_includes_cache": True,
                "elapsed_ms": 34_000,
            }) + "\n",
            encoding="utf-8",
        )
        win._session_telemetry = load_session_telemetry(sess_dir)
        assert win._session_telemetry.last_request_model == "deepseek-v4.1-flash"
        assert win._session_telemetry.last_request_provider == "dashscope"

        conv = Conversation()
        conv.add_user("历史长会话。" * 80)
        conv.add_assistant("已完成分析。" * 80)
        win.conversation = conv
        # 模拟用户之前切过下拉框导致 metadata.model 已被改写为 glm-5.4
        metadata = SimpleNamespace(model="glm-5.4", provider="zhipu")
        win._provider_changed(1)
        win.conversation_view._seed_restored_anchor_window(conv, metadata)
        win.context_ring.refresh()

        assert conv._anchor_model == "deepseek-v4.1-flash"
        assert conv._anchor_provider == "dashscope"
        assert conv._anchor_window_tokens == 1_000_000
        assert win.context_ring.window_tokens == 1_000_000
    finally:
        win.close()
        win.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()


def test_sending_on_smaller_model_does_not_flash_100_percent_before_compaction(qapp, monkeypatch, tmp_path):
    """切到小窗模型按下发送后，自动压缩完成前圆环不闪红 100%，装配通过后平滑切至新窗口。"""
    from codepulse.agent.types import Event
    from codepulse.desktop import desktop_events as events

    providers = [
        ProviderConfig("dashscope", "openai-compat", "offline-key", "deepseek-v4.1-flash"),
        ProviderConfig("zhipu", "openai-compat", "offline-key", "glm-5.4"),
    ]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    win = desktop_glass.SilverDesktopApp(tmp_path)
    win.show()
    qapp.processEvents()
    try:
        conv = Conversation()
        conv.add_user("历史长任务" * 30)
        conv.add_assistant("已完成。" * 30)
        conv.update_usage(
            574_000,
            0,
            model="deepseek-v4.1-flash",
            provider="dashscope",
            window_tokens=1_000_000,
        )
        win.conversation = conv
        win._provider_changed(1)
        qapp.processEvents()

        # 按下发送：busy=True 且 TurnStateSync(512K) 到达，但自动压缩尚未完成
        win.busy = True
        win._turn_provider_config = providers[1]
        win.conversation_view._handle_turn_state_sync(events.TurnStateSync(
            tool_count=0,
            mcp_summary=(),
            context_window=512_000,
            live_provider=None,
            live_registry=None,
            live_permission=None,
        ))
        assert win.context_ring.window_tokens == 1_000_000
        assert win.context_ring._percent_text() == "57.4%"

        # 自动压缩替换历史 + 后端请求装配通过发出 context_size=512_000
        conv.replace_messages(conv.history[-1:])
        win.conversation_view._handle_model_event(Event(context_used=25_000, context_size=512_000))
        assert win.context_ring.window_tokens == 512_000
        assert conv._anchor_model == "glm-5.4"
        assert conv._anchor_window_tokens == 512_000
        assert float(win.context_ring._percent_text().rstrip("%")) < 20.0
    finally:
        win.busy = False
        win.close()
        win.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()


def test_tui_context_meter_never_renders_over_100_percent():
    over_no_thresh = tui_view.context_meter(574_000, 512_000)
    assert over_no_thresh is not None
    assert over_no_thresh.style == tui_view.RED
    assert over_no_thresh.plain == "ctx 100% (574K/512K)"
    assert "112%" not in over_no_thresh.plain

    over_with_thresh = tui_view.context_meter(574_100, 512_000, 415_464)
    assert over_with_thresh is not None
    assert over_with_thresh.style == tui_view.RED
    assert over_with_thresh.plain == "ctx 100% (574.1K/512K)"
