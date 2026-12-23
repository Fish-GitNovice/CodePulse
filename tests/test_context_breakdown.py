"""Tests for complete context window breakdown and overhead reconciliation."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse.conversation import Conversation
from codepulse.desktop import desktop_glass
from codepulse.desktop.shell.desktop_panels import _context_breakdown, _context_breakdown_grouped
from codepulse.llm import ImageBlock, Message, ThinkingBlock, ToolUseBlock


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


@pytest.fixture
def window(qapp, monkeypatch, tmp_path):
    providers = [SimpleNamespace(name="local", model="test-model")]
    monkeypatch.setattr(desktop_glass, "load", lambda _path: SimpleNamespace(providers=providers))
    client = desktop_glass.SilverDesktopApp(tmp_path)
    client.show()
    qapp.processEvents()
    QTest.qWait(40)
    yield client
    client.close()
    client.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QApplication.processEvents()


def test_empty_conversation_keeps_ring_and_popup_zero(window):
    window.context_ring.refresh()
    assert window.context_ring.used == 0
    window.context_ring.show_popup()
    assert not window.context_ring.popup.isVisible()


def test_complete_breakdown_covers_all_prompt_tool_and_history_layers(window, tmp_path):
    # Populate instructions, long-term memory, active skill, MCP tool registry, and full history blocks.
    window.instruction_text = "项目规范：始终保持完整测试覆盖。" * 10
    (tmp_path / ".codepulse" / "memory").mkdir(parents=True, exist_ok=True)
    window.memory_manager.user_dir = tmp_path / ".codepulse" / "user_memory"
    window.memory_manager.project_dir.mkdir(parents=True, exist_ok=True)
    (window.memory_manager.project_dir / "MEMORY.md").write_text("- 架构约定：前端组件居中对齐\n" * 6, encoding="utf-8")
    window.active_skills.activate("context-audit", "检查上下文窗口所有层级的占用情况。" * 8)

    window.live_registry = SimpleNamespace(
        count=lambda: 3,
        is_system_tool=lambda name: name in {"read", "edit"},
        definitions=lambda: [
            {"name": "read", "description": "Read a file from disk", "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}}},
            {"name": "edit", "description": "Edit file contents", "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}}},
            {"name": "mcp__demo__query", "description": "Query remote MCP knowledge base", "input_schema": {"type": "object", "properties": {"q": {"type": "string"}}}},
        ],
    )

    conv = Conversation()
    conv.add_user(
        "请分析这个项目的完整上下文构成。" * 20,
        images=[ImageBlock("image/png", "ZmFrZQ==")],
        attachment_context="附带说明文档内容" * 15,
    )
    conv.add_assistant(
        "我先读取相关文件。",
        tool_uses=[ToolUseBlock("t1", "mcp__demo__query", {"q": "architecture"})],
        thinking_blocks=[ThinkingBlock("需要先核对系统提示词与工具定义。" * 15, "sig-123")],
    )
    conv.add_tool_result("t1", "工具返回结果：" + ("详情内容 " * 40))
    window.conversation = conv
    window.context_window = 200_000

    window.context_ring.refresh()
    used = window.context_ring.used
    assert used > conv.units(), "无服务端锚点时，用量应计入系统提示与工具定义开销"

    groups, _ = _context_breakdown_grouped(window, used, 200_000)
    by_name = {name: (tokens, is_rem, children) for name, tokens, _, is_rem, children in groups}

    for required in ("消息", "系统提示", "系统工具", "技能", "MCP 工具", "剩余空间"):
        assert required in by_name
        assert by_name[required][0] > 0, f"{required} 应为正数"

    assert sum(tokens for tokens, _, _ in by_name.values()) == 200_000
    msg_children = {name: tokens for name, tokens, _ in by_name["消息"][2]}
    for sub in ("对话消息", "思考过程", "工具调用与结果", "附件与图片"):
        assert msg_children[sub] > 0
    prompt_children = {name: tokens for name, tokens, _ in by_name["系统提示"][2]}
    for sub in ("系统提示词", "项目指令与记忆"):
        assert prompt_children[sub] > 0

    window.context_ring.show_popup()
    popup = window.context_ring.popup
    assert popup.isVisible()
    assert not popup._cache_title.isVisible()
    # 默认仅显示 6 条精简分组，不再一次铺开 10 行。
    assert len(popup._row_widgets) == 6
    assert all(not sub.isVisible() for sub in popup._sub_containers)

    # 点击「消息」可就地展开其 4 条子明细，弹窗仍保持打开且不超出窗口。
    msg_row = popup._row_widgets[0]
    QTest.mouseClick(msg_row, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert popup.isVisible()
    assert popup._sub_containers[0].isVisible()
    assert len(popup._row_widgets) == 6

    # Displayed percentages across top-level categories must match the header usage % and total 100.0%.
    row_pcts = []
    for row in popup._row_widgets:
        labels = row.findChildren(type(popup.usage))
        row_pcts.append(int(round(float(labels[-1].text().rstrip("%")) * 10)))
    assert sum(row_pcts) == 1000
    used_pct_from_rows = sum(row_pcts[:-1])
    header_pct = int(round(float(popup.usage.text().split()[1].rstrip("%")) * 10))
    assert used_pct_from_rows == header_pct
    popup.hide()


def test_offloaded_tool_results_do_not_inflate_ring_or_breakdown(window):
    from dataclasses import replace

    conv = Conversation()
    conv.add_user("请读取大日志")
    huge_output = "日志明细行内容。" * 6000
    stub_output = "[已转存 54,000 字符到 attachments/t1.txt]"
    conv.add_assistant("读取。", tool_uses=[ToolUseBlock("t1", "read", {"path": "app.log"})])
    conv.add_tool_result("t1", huge_output)
    window.conversation = conv
    window.context_window = 200_000

    # Simulate Layer-1 spill recorded in context_runtime + real API anchor on projected request.
    window.context_runtime.replacements.replacements["t1"] = stub_output
    projected = [
        conv.history[0],
        conv.history[1],
        replace(conv.history[2], tool_results=[replace(conv.history[2].tool_results[0], content=stub_output)]),
    ]
    conv.update_usage(25_000, 500, messages=projected, request_overhead_tokens=18_000)

    window.context_ring.refresh()
    # Must match the exact anchored server token count (25,500), NOT raw un-spilled history (+~54,000).
    assert window.context_ring.used == 25_500

    rows, _ = _context_breakdown(window, window.context_ring.used, 200_000)
    by_name = {name: tokens for name, tokens, _, _ in rows}
    assert sum(t for _, t, _, is_rem in rows if not is_rem) == 25_500
    assert by_name["消息"] < 1_000


def test_anchored_session_separates_overhead_without_double_counting(window):
    conv = Conversation()
    conv.add_user("你好" * 80)
    conv.add_assistant("收到。", tool_uses=[ToolUseBlock("t1", "read", {"path": "a.py"})])
    conv.add_tool_result("t1", "文件内容" * 100)
    conv.update_usage(60_000, 1_500, cache_read=45_000, input_includes_cache=True, request_overhead_tokens=18_000)
    window.conversation = conv
    window.context_window = 200_000

    window.context_ring.refresh()
    assert window.context_ring.used == conv.estimate_tokens()

    rows, _ = _context_breakdown(window, window.context_ring.used, 200_000)
    non_rem = [tokens for _, tokens, _, is_rem in rows if not is_rem]
    rem = [tokens for _, tokens, _, is_rem in rows if is_rem][0]
    assert sum(non_rem) == window.context_ring.used
    assert sum(non_rem) + rem == 200_000

    by_name = {name: tokens for name, tokens, _, _ in rows}
    assert by_name["系统提示"] > 0
    assert by_name["系统工具"] > 0
    assert by_name["消息"] > 0
    assert by_name["MCP 工具"] == 0


def test_cache_block_has_its_own_input_total_and_hides_without_stats(window):
    window.conversation.add_user("请检查缓存显示状态" * 10)
    window.context_window = 200_000
    window.cache_read_tokens = 40_000
    window.last_input_tokens = 10_000

    ring = window.context_ring
    ring.hide_popup()
    ring.show_popup()
    assert ring.popup._cache_title.text() == "上次请求输入"
    assert ring.popup._cache_total.text() == "50K"
    assert ring.popup._cache_title.isVisible()
    assert ring.popup._cache_divider.isVisible()
    assert ring.popup._cache_bar.isVisible()
    assert len(ring.popup._cache_widgets) == 2

    cache_pcts = [int(round(float(row.findChildren(type(ring.popup.usage))[-1].text().rstrip("%")) * 10))
                  for row in ring.popup._cache_widgets]
    assert cache_pcts == [800, 200]

    window.cache_read_tokens = 0
    window.last_input_tokens = None
    window.total_input_tokens = 0
    ring.show_popup()
    assert not ring.popup._cache_title.isVisible()
    assert not ring.popup._cache_total.isVisible()
    assert not ring.popup._cache_divider.isVisible()
    assert not ring.popup._cache_bar.isVisible()
    assert ring.popup._cache_widgets == []
    ring.hide_popup()


def test_context_popup_distinguishes_window_headroom_and_cached_input(window):
    popup = window.context_ring.popup
    cache = [("已复用缓存", 23_320, "#5B8DEF"), ("未复用缓存", 21_380, "#E69B5C")]
    popup.set_values(75_000, 1_000_000, 903_464, 52, cache_stats=cache,
                     basis="实测校准", window_source="known")
    assert popup._fraction.text() == "75K / 1M"
    assert popup.usage.text() == "已使用 7.5%"
    assert popup._title.text() == "上下文窗口"
    assert "实测校准 · 内置规则" in popup._title.toolTip()
    assert popup._threshold.isHidden() and popup._headroom.isHidden()
    assert popup._main_bar.marker == 0.903464
    assert popup._threshold.text() == "压缩阈值 903.5K"
    assert popup._headroom.text() == "距阈值还有 828.5K"
    assert "828,464" in popup._headroom.toolTip()
    assert popup._cache_total.text() == "44.7K"
    assert [row.findChildren(type(popup.usage))[-1].text() for row in popup._cache_widgets] == ["52.2%", "47.8%"]

    popup.set_values(75_000, 1_000_000, 903_464, 52, cache_stats=cache, cache_estimated=True,
                     auto_compact=False, window_source="default")
    assert popup._headroom.text() == "自动压缩已关闭"
    assert "默认回退" in popup._title.toolTip()
    assert "估算" in popup._cache_title.text()
    popup.set_values(75_000, 1_000_000, 903_464, 52, cache_stats=cache, show_usage=False)
    assert not popup._fraction.text() and "tokens" not in popup._fraction.toolTip()
    assert popup._threshold.text() == "压缩阈值 90.3%"
    assert "tokens" not in popup._headroom.toolTip() and "tokens" not in popup._threshold.toolTip()
    popup.set_values(850_000, 1_000_000, 903_464, 0)
    assert not popup._threshold.isHidden() and not popup._headroom.isHidden()
    assert popup._headroom.text() == "距阈值还有 53.5K"
    assert not popup._cache_total.text() and not popup._cache_widgets


def test_refresh_caches_overhead_and_avoids_history_walk(window, monkeypatch):
    import codepulse.conversation as conversation_module

    conv = Conversation(history=[Message(role="user", content="预热消息" * 20)])
    conv.units()
    window.conversation = conv
    window.context_ring.refresh()

    calls = []
    orig = conversation_module._message_units
    monkeypatch.setattr(conversation_module, "_message_units", lambda m: (calls.append(m), orig(m))[1])

    cache_before = getattr(window, "_context_overhead_cache", None)
    window.context_ring.refresh()
    assert calls == []
    assert getattr(window, "_context_overhead_cache", None) is cache_before


def test_100_percent_label_never_clips_right_edge(window):
    import math
    from PySide6.QtGui import QFontMetricsF
    from PySide6.QtWidgets import QLabel

    window.conversation.add_user("检查 100.0% 右侧是否被固定列宽裁剪")
    window.context_window = 200_000
    window.cache_read_tokens = 0
    window.last_input_tokens = 1100

    ring = window.context_ring
    ring.hide_popup()
    ring.show_popup()
    assert len(ring.popup._cache_widgets) == 2

    pct_lbl = ring.popup._cache_widgets[1].findChildren(QLabel)[-1]
    assert pct_lbl.text() == "100.0%"
    fm = QFontMetricsF(pct_lbl.font())
    needed = max(fm.horizontalAdvance("100.0%"), fm.boundingRect("100.0%").width())
    assert pct_lbl.width() >= math.ceil(needed) + 2
    ring.hide_popup()
