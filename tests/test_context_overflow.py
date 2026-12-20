"""Regression tests for context-window overflow (>100%) and cross-model switching."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QColor, QFontMetricsF, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel

from codepulse.compact.budget import compaction_threshold, evaluate_context_pressure
from codepulse.config import ProviderConfig
from codepulse.conversation import Conversation
from codepulse.desktop import desktop_glass
from codepulse.desktop.shell import desktop_panels
from codepulse.desktop.theme import desktop_theme as theme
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
    assert p_over.raw_ratio == pytest.approx(574_000 / 512_000)


def test_resolve_context_window_info_sources():
    explicit = resolve_context_window_info(300_000, "glm-5.4", "openai-compat")
    assert explicit.tokens == 300_000 and explicit.source == "explicit"

    known = resolve_context_window_info(None, "deepseek-v4.1-flash-1017", "openai-compat")
    assert known.tokens == 1_000_000 and known.source == "known"

    fallback = resolve_context_window_info(None, "glm-5.4", "openai-compat")
    assert fallback.tokens == 512_000 and fallback.source == "default"


def test_conversation_anchor_tracks_source_model_and_clears_on_replace():
    conv = Conversation()
    conv.add_user("你好")
    assert conv.anchor_matches("glm-5.4", "zhipu")

    conv.update_usage(500_000, 10_000, model="deepseek-v4.1-flash", provider="dashscope")
    assert conv.anchor_matches("deepseek-v4.1-flash", "dashscope")
    assert not conv.anchor_matches("glm-5.4", "zhipu")
    assert not conv.anchor_matches("deepseek-v4.1-flash", "other-relay")

    conv.replace_messages(conv.history)
    assert conv._anchor_model == ""
    assert conv._anchor_provider == ""
    assert conv.anchor_matches("glm-5.4", "zhipu")


def test_segmented_bar_overflow_normalizes_segments_without_clipping_tail(qapp):
    """超过 100% 时分段条必须按未截断总和归一化，确保末尾分类完整可见。"""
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


def test_switch_from_1m_to_512k_enters_overflow_state_cleanly(qapp, monkeypatch, tmp_path):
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
        conv.add_user("请优化整套游戏渲染与碰撞性能。" * 20)
        conv.add_assistant("收到，我先读取源码。", tool_uses=[ToolUseBlock("t1", "read", {"path": "game.html"})])
        conv.add_tool_result("t1", "源码内容" * 80)
        conv.update_usage(574_000, 0, model="deepseek-v4.1-flash", provider="dashscope")
        win.conversation = conv
        win.show_usage = True
        win.cache_read_tokens = 450_000
        win.last_input_tokens = 124_000
        # 模拟上一轮 DeepSeek 结束后留在窗口上的 live_provider
        win.live_provider = SimpleNamespace(
            name="dashscope",
            model="deepseek-v4.1-flash",
            _max_output_tokens=131_072,
        )

        win.context_ring.refresh()
        assert win.context_ring.window_tokens == 1_000_000
        assert win.context_ring._percent_text() == "57.4%"
        assert not win.context_ring.pressure.is_overflow

        # 切换到 512K 默认窗口的 GLM-5.4
        win._provider_changed(1)
        qapp.processEvents()

        ring = win.context_ring
        assert win.live_provider is None
        assert ring.window_tokens == 512_000
        # 阈值必须改用 GLM-5.4 自身输出预算（65_536），不能继续用旧模型遗留的 131_072
        assert ring.threshold == compaction_threshold(512_000, 65_536)
        assert ring.pressure.is_overflow
        assert ring.window_source == "default"
        assert ring.cross_model_anchor is True
        assert ring._percent_text() == "已超窗"
        assert "112" not in ring._percent_text()
        assert ring.ratio() == 1.0
        assert ring._colour().name() == theme.token_color("danger").name()
        assert "超出" in ring.accessibleDescription()

        # 点开弹窗：检查超窗标题、100% 归一化明细、隐藏跨模型旧缓存、说明文案与一键压缩入口
        ring.show_popup()
        popup = ring.popup
        assert popup.isVisible()
        assert popup.usage.text() == "已超出窗口 +62.0k"
        assert popup._fraction.text() == "574.0k / 512.0k"
        row_names = [row.findChildren(QLabel)[0].text() for row in popup._row_widgets]
        assert "剩余空间" not in row_names

        row_pcts = []
        for row in popup._row_widgets:
            pct_lbl = row.findChildren(QLabel)[-1]
            val = int(round(float(pct_lbl.text().rstrip("%")) * 10))
            assert val <= 1000
            fm = QFontMetricsF(pct_lbl.font())
            assert pct_lbl.width() >= fm.horizontalAdvance(pct_lbl.text())
            row_pcts.append(val)
        assert sum(row_pcts) == 1000

        # 跨模型后不展示旧模型的缓存复用统计
        assert not popup._cache_bar.isVisible()
        assert popup._cache_widgets == []

        # 底部说明同时解释超窗自动压缩、默认 512K 窗口可调整、以及跨模型锚点估算，且折行不被裁底
        assert popup._notice_box.isVisible()
        notice = popup._notice_label.text()
        assert "自动压缩" in notice
        assert "默认窗口" in notice
        assert "DeepSeek" in notice
        needed_h = popup._notice_label.heightForWidth(popup._notice_label.width())
        assert popup._notice_label.height() >= needed_h

        # 一键「立即压缩」入口可用且点击触发 _start_compact
        triggered = []
        monkeypatch.setattr(win, "_start_compact", lambda: triggered.append(True))
        assert popup._compact_action.isVisible()
        QTest.mouseClick(popup._compact_action, Qt.MouseButton.LeftButton)
        qapp.processEvents()
        assert triggered == [True]
        assert not popup.isVisible()
    finally:
        win.close()
        win.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()


def test_extreme_overflow_1m_to_32k_explicit_window_stays_compact(qapp, monkeypatch, tmp_path):
    providers = [
        ProviderConfig("dashscope", "openai-compat", "offline-key", "deepseek-v4.1-flash"),
        ProviderConfig("custom", "openai-compat", "offline-key", "small-32k", context_window=32_000),
    ]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    win = desktop_glass.SilverDesktopApp(tmp_path)
    win.show()
    qapp.processEvents()
    try:
        win.conversation.add_user("长上下文任务" * 30)
        win.conversation.update_usage(800_000, 0, model="deepseek-v4.1-flash", provider="dashscope")
        win._provider_changed(1)
        qapp.processEvents()

        ring = win.context_ring
        assert ring._percent_text() == "已超窗"
        assert ring.width() < 120
        assert ring.window_source == "explicit"

        ring.show_popup()
        popup = ring.popup
        assert popup.usage.text() == "已超出窗口 +768.0k"
        assert popup._fraction.text() == "800.0k / 32.0k"
        assert "默认窗口" not in popup._notice_label.text()
        pcts = [
            int(round(float(row.findChildren(QLabel)[-1].text().rstrip("%")) * 10))
            for row in popup._row_widgets
        ]
        assert sum(pcts) == 1000
        ring.hide_popup()
    finally:
        win.close()
        win.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.processEvents()


def test_tui_context_meter_overflow_never_renders_over_100_percent():
    over_no_thresh = tui_view.context_meter(574_000, 512_000)
    assert over_no_thresh is not None
    assert over_no_thresh.style == tui_view.RED
    assert over_no_thresh.plain == "ctx 已超窗 (574K/512K, +62K)"
    assert "112%" not in over_no_thresh.plain

    over_with_thresh = tui_view.context_meter(574_100, 512_000, 415_464)
    assert over_with_thresh is not None
    assert over_with_thresh.style == tui_view.RED
    assert over_with_thresh.plain == "ctx 已超窗 (574.1K/512K, +62.1K)"
