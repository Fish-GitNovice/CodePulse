"""Regressions for cold-restart long-context session open optimizations."""
from __future__ import annotations

import shutil
from types import SimpleNamespace

from PySide6.QtWidgets import QApplication

import codepulse.conversation as conv_mod
import codepulse.session_cache as session_cache
import codepulse.sessions as sessions_module
from codepulse.conversation import Conversation
from codepulse.llm import ImageBlock, ToolResultBlock, ToolUseBlock


def _build_large_conv(turns: int = 80) -> Conversation:
    conv = Conversation()
    blob = "x" * 2400
    for idx in range(turns):
        conv.add_user(f"问题 {idx}")
        conv.add_assistant(
            f"处理 {idx}",
            tool_uses=[ToolUseBlock(f"tu_{idx}", "read", {"path": f"mod_{idx % 5}.py"}, '{"path":"a"}')],
        )
        conv.add_tool_result(f"tu_{idx}", blob)
        conv.add_assistant(f"完成 {idx}")
    return conv


def test_oversized_session_uses_compact_state_cache_and_hydrates_units(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEPULSE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(sessions_module, "_MAX_STATE_CACHE_BYTES", 8192)
    sessions_module.set_client(sessions_module.CLIENT_DESKTOP)

    conv = _build_large_conv(turns=20)
    expected_units = conv.units()
    expected_breakdown = conv.unit_breakdown()
    sessions_module.save_session(str(tmp_path), "compact-long", conv, title="compact-long")

    entry = session_cache.entry_dir(sessions_module.sessions_dir(str(tmp_path)), "compact-long")
    assert entry is not None
    assert not (entry / "state.json").exists()
    assert (entry / "state.z").is_file()
    assert (entry / "meta.json").is_file()

    # 冷加载一次：命中路径回写的缓存带上预计算的估算单位（模拟上次运行打开过）。
    shutil.rmtree(entry)
    sessions_module.load_session(str(tmp_path), "compact-long")
    assert (entry / "state.z").is_file()

    called = []
    orig_detailed = conv_mod._message_units_detailed

    def spy_detailed(m):
        called.append(m.role)
        return orig_detailed(m)

    monkeypatch.setattr(conv_mod, "_message_units_detailed", spy_detailed)
    meta, loaded = sessions_module.load_session(str(tmp_path), "compact-long")
    assert meta.message_count == len(conv.history)
    assert loaded._units_count == len(loaded.history)
    assert loaded.units() == expected_units
    assert loaded.unit_breakdown() == expected_breakdown
    assert called == []


def test_corrupt_compact_state_falls_back_cleanly_to_jsonl(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEPULSE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(sessions_module, "_MAX_STATE_CACHE_BYTES", 8192)
    sessions_module.set_client(sessions_module.CLIENT_DESKTOP)

    conv = _build_large_conv(turns=10)
    sessions_module.save_session(str(tmp_path), "corrupt-z", conv, title="corrupt-z")
    entry = session_cache.entry_dir(sessions_module.sessions_dir(str(tmp_path)), "corrupt-z")
    assert entry is not None and (entry / "state.z").is_file()

    (entry / "state.z").write_bytes(b"CPZ1\x00\x00\x00\x10not-valid-zlib-data")
    meta, loaded = sessions_module.load_session(str(tmp_path), "corrupt-z")
    assert meta.message_count == len(conv.history)
    assert [m.content for m in loaded.history] == [m.content for m in conv.history]


def test_load_session_warms_list_sessions_without_rescanning_jsonl(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEPULSE_CACHE_DIR", str(tmp_path / "cache"))
    sessions_module.set_client(sessions_module.CLIENT_DESKTOP)
    conv = _build_large_conv(turns=12)
    sessions_module.save_session(str(tmp_path), "warm-meta", conv, title="warm-meta")

    entry = session_cache.entry_dir(sessions_module.sessions_dir(str(tmp_path)), "warm-meta")
    assert entry is not None
    (entry / "meta.json").unlink(missing_ok=True)
    sessions_module._listed_jsonl_meta.cache_clear()

    pending = []
    with sessions_module.defer_cache_writes(pending):
        sessions_module.load_session(str(tmp_path), "warm-meta")

    scans = []
    orig_scan = sessions_module._scan_jsonl_meta
    monkeypatch.setattr(sessions_module, "_scan_jsonl_meta", lambda p, sid: (scans.append(sid), orig_scan(p, sid))[1])

    listed = sessions_module.list_sessions(str(tmp_path))
    assert [m.session_id for m in listed] == ["warm-meta"]
    assert scans == []


def test_conversation_history_features_tracks_tools_and_images():
    conv = Conversation()
    assert conv._history_features() == ((), False)

    conv.add_user("hello")
    conv.add_assistant("run", tool_uses=[ToolUseBlock("t1", "read", {"path": "a.py"})])
    conv.add_tool_result("t1", "ok")
    assert conv._history_features() == (("read",), False)

    conv.add_assistant("run2", tool_uses=[ToolUseBlock("t2", "grep", {"pattern": "x"}), ToolUseBlock("t3", "read", {})])
    conv.add_tool_results([ToolResultBlock("t2", "match"), ToolResultBlock("t3", "img", image=ImageBlock("image/png", "YWJj", "a.png"))])
    assert conv._history_features() == (("read", "grep"), True)

    conv.replace_messages([conv.history[0]])
    assert conv._history_features() == ((), False)


def _rich_page_conversation(turns: int) -> Conversation:
    code = "\n".join(f"def helper_{k}(x):\n    return x + {k}" for k in range(6))
    table = "| A | B |\n| --- | --- |\n| 1 | 2 |"
    conv = Conversation()
    for idx in range(turns):
        conv.add_user(f"检查 {idx}")
        conv.add_assistant(f"读取 {idx}", tool_uses=[ToolUseBlock(f"t{idx}", "read", {"path": f"m{idx}.py"})])
        conv.add_tool_result(f"t{idx}", "ok")
        conv.add_assistant(f"结论 {idx}\n\n```python\n{code}\n```\n\n{table}")
    return conv


def test_structural_first_screen_cost_sends_rich_pages_to_background(tmp_path, monkeypatch):
    """字符不多、但满屏工具卡片 / 代码卡片 / 表格的首屏，必须交给后台分片渲染。

    实测 12 轮这样的首屏只有约 5 万字符，却在界面线程上同步画了 1.5 s；
    纯字符估算看不见建控件的成本，于是放它走了同步路径。
    """
    from codepulse.desktop.chat import desktop_conversations
    from codepulse.history_window import HISTORY_PAGE_CHARS

    monkeypatch.setenv("CODEPULSE_CACHE_DIR", str(tmp_path / "cache"))
    sessions_module.set_client(sessions_module.CLIENT_DESKTOP)
    sessions_module.save_session(str(tmp_path), "rich", _rich_page_conversation(12), title="rich")
    plain = Conversation()
    for idx in range(1_000):
        plain.add_user(f"问题 {idx}")
        plain.add_assistant(f"回答 {idx}")
    sessions_module.save_session(str(tmp_path), "plain", plain, title="plain")

    # 分页 / 终端口径不变：纯字符估算仍在预算内。
    chars = sessions_module.first_screen_work(str(tmp_path), "rich", records=48)
    assert chars < HISTORY_PAGE_CHARS
    rich = sessions_module.first_screen_work(str(tmp_path), "rich", records=48, structural=True)
    assert rich >= desktop_conversations.SYNC_RENDER_BUDGET
    # 一千轮短消息的首屏仍然同步：别为轻页面白起线程、闪状态行。
    light = sessions_module.first_screen_work(str(tmp_path), "plain", records=48, structural=True)
    assert light < desktop_conversations.SYNC_RENDER_BUDGET

    gate = desktop_conversations.DesktopConversationView._requires_background_load
    assert gate(str(tmp_path), "rich") is True
    assert gate(str(tmp_path), "plain") is False


def test_render_overhead_counts_cards_without_touching_pagination():
    from codepulse.history_window import history_window_start, record_display_chars, record_render_overhead
    from codepulse.llm import Message

    plain = Message(role="assistant", content="普通回答")
    fenced = Message(role="assistant", content="说明\n```python\nx = 1\n```\n\n| A | B |\n| --- | --- |\n| 1 | 2 |")
    tooled = Message(role="assistant", content="", tool_uses=[ToolUseBlock("a", "read", {}), ToolUseBlock("b", "grep", {})])
    assert record_render_overhead(fenced) > record_render_overhead(plain)
    assert record_render_overhead(tooled) > record_render_overhead(plain)
    # 未闭合围栏不算一张代码卡片；正文里单独的竖线也不算表格。
    assert record_render_overhead(Message(role="assistant", content="```python\nx")) == record_render_overhead(plain)
    assert record_render_overhead(Message(role="assistant", content="a | b")) == record_render_overhead(plain)
    # 分页切点只看字符估算。
    history = [fenced] * 100
    assert history_window_start(history, len(history)) == 100 - min(
        48, 60_000 // record_display_chars(fenced))


def test_image_heavy_session_skips_futile_compact_state_compression(tmp_path, monkeypatch):
    """截图 Base64 压不动：超过压缩缓存上限时别白花几秒 zlib，最后再丢掉。"""
    monkeypatch.setenv("CODEPULSE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(sessions_module, "_MAX_STATE_CACHE_BYTES", 8192)
    monkeypatch.setattr(sessions_module, "_MAX_COMPACT_STATE_CACHE_BYTES", 64 * 1024)
    sessions_module.set_client(sessions_module.CLIENT_DESKTOP)

    conv = Conversation()
    for idx in range(4):
        conv.add_user(f"截图 {idx}")
        conv.add_assistant("看图", tool_uses=[ToolUseBlock(f"s{idx}", "screenshot", {})])
        conv.add_tool_results([ToolResultBlock(f"s{idx}", "ok", image=ImageBlock("image/png", "QUJD" * 12_000, "s.png"))])
        conv.add_assistant(f"完成 {idx}")

    compressed = []
    orig_compress = session_cache.zlib.compress
    monkeypatch.setattr(session_cache.zlib, "compress", lambda *a, **k: (compressed.append(1), orig_compress(*a, **k))[1])
    sessions_module.save_session(str(tmp_path), "shots", conv, title="shots")

    entry = session_cache.entry_dir(sessions_module.sessions_dir(str(tmp_path)), "shots")
    assert entry is not None and (entry / "meta.json").is_file()
    assert not (entry / "state.z").exists()
    assert compressed == []
    _, loaded = sessions_module.load_session(str(tmp_path), "shots")
    assert len(loaded.history) == len(conv.history)


def test_meta_replace_pos_skips_reverse_scan_when_state_cache_skipped(tmp_path, monkeypatch):
    """图片型大档案不写 state.z 时，meta.json 里的 replace_pos 应跳过整档倒序扫描。"""
    monkeypatch.setenv("CODEPULSE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(sessions_module, "_MAX_STATE_CACHE_BYTES", 8192)
    monkeypatch.setattr(sessions_module, "_MAX_COMPACT_STATE_CACHE_BYTES", 64 * 1024)
    sessions_module.set_client(sessions_module.CLIENT_DESKTOP)

    conv = Conversation()
    for idx in range(6):
        conv.add_user(f"问题 {idx} " + "a" * 50_000)
        conv.add_assistant("看图", tool_uses=[ToolUseBlock(f"s{idx}", "screenshot", {})])
        conv.add_tool_results([ToolResultBlock(f"s{idx}", "ok", image=ImageBlock("image/png", "QUJD" * 8_000, "s.png"))])
    sessions_module.save_session(str(tmp_path), "rpos", conv, title="rpos")

    entry = session_cache.entry_dir(sessions_module.sessions_dir(str(tmp_path)), "rpos")
    assert entry is not None and (entry / "meta.json").is_file()
    assert not (entry / "state.z").exists()
    # 先冷载入一次确保 meta.json 带上 feed_file 写出的 replace_pos。
    sessions_module.load_session(str(tmp_path), "rpos")

    scans = []
    orig_find = sessions_module._find_last_replace_pos
    monkeypatch.setattr(
        sessions_module,
        "_find_last_replace_pos",
        lambda *a, **k: (scans.append(True), orig_find(*a, **k))[1],
    )
    _, loaded = sessions_module.load_session(str(tmp_path), "rpos")
    assert len(loaded.history) == len(conv.history)
    assert scans == []


def test_overview_tool_rows_build_in_slices(monkeypatch):
    """上百条工具调用的会话：切换时只同步建首屏几行，其余交给事件循环分片补齐。"""
    app = QApplication.instance() or QApplication([])
    from codepulse.desktop.shell import desktop_overview_panel as panel
    from codepulse.desktop.shell.desktop_overview_state import OverviewSnapshot, ToolCallItem

    host = panel.OverviewPanelContent(
        SimpleNamespace(window=None, snapshot=OverviewSnapshot()),
        SimpleNamespace(toggle_pinned=lambda: None),
    )
    scheduled = []
    single_shot = panel.QTimer.singleShot

    def schedule(delay, *args):
        if len(args) == 2 and args[0] is host:
            assert delay == 0
            scheduled.append(args[1])
        else:
            single_shot(delay, *args)

    monkeypatch.setattr(panel.QTimer, "singleShot", schedule)
    # Hidden panels intentionally postpone the second batch until showEvent.
    monkeypatch.setattr(host, "isVisible", lambda: True)
    calls = tuple(ToolCallItem(tool_id=f"t{i}", name="read", summary=f"f{i}.py", status="ok") for i in range(100))
    try:
        host._sync_tool_rows(calls)
        assert len(host._tool_rows) == host._INITIAL_TOOL_ROW_BATCH < len(calls)
        while len(host._tool_rows) < len(calls):
            assert len(scheduled) == 1
            before = len(host._tool_rows)
            scheduled.pop()()
            assert 0 < len(host._tool_rows) - before <= host._TOOL_ROW_SLICE
        assert not scheduled
        assert [row.tool_id for row in host._tool_rows] == [item.tool_id for item in calls]
        assert host._tool_rows_pending == ()
    finally:
        host.deleteLater()
        app.processEvents()


def test_markdown_fragment_renders_code_tables_and_inline_code_with_cached_formats():
    app = QApplication.instance() or QApplication([])
    from codepulse.desktop.chat.desktop_chat import ChatMessage

    msg = ChatMessage("assistant", "CodePulse")
    msg.set_width(700)
    try:
        msg._append_markdown(
            "### 标题\n\n查看 `src/app.py`：\n\n```python\ndef add(a, b):\n    return a + b\n```\n\n| A | B |\n| - | - |\n| 1 | 2 |",
            done=True,
        )
        plain = msg.body.toPlainText()
        assert "标题" in plain
        assert "def add(a, b):" in plain
        assert len(msg._code_block_ranges()) == 1
    finally:
        msg.deleteLater()
        app.processEvents()
