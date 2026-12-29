"""Tests for the Global Search & Command Palette (Ctrl+K) and upgraded LeftActivityRail."""
from __future__ import annotations

from datetime import date
import time
from types import SimpleNamespace

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse import quota_feature
from codepulse.conversation import Conversation
from codepulse.desktop.shell.desktop_activity_rail import (
    plugin_badge_status,
    usage_badge_status,
)
from codepulse.desktop.shell.desktop_command_palette import (
    _HEADER_ROLE,
    _ITEM_ROLE,
    build_snippet,
    extract_message_text,
    search_desktop_messages,
)
from codepulse.desktop.shell.desktop_shortcuts import (
    CUSTOMIZABLE_SHORTCUTS,
    apply_window_shortcuts,
    save_custom_shortcuts,
)
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.plugins.marketplace import MarketplaceEntry
from codepulse.provider_quota import (
    _store_cache,
    cached_quota_alert_summary,
    invalidate_quota_cache,
)
from codepulse.sessions import CLIENT_DESKTOP, CLIENT_TERMINAL, save_session, set_client
from codepulse.usage_stats import UsageDataset, UsageEvent
from test_desktop_redesign import app, settle, window  # noqa: F401


# ── Pure search-engine unit tests ───────────────────────────────────────────


def test_extract_message_text_and_snippet_building():
    assert extract_message_text({"role": "user", "content": "排查 OAuth 超时问题"}) == ("你", "排查 OAuth 超时问题")
    assert extract_message_text({
        "role": "assistant",
        "content": [
            {"type": "thinking", "text": "内部思考不应暴露"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
            {"type": "text", "text": "建议将 timeout 从 15s 调整为 45s"},
        ],
    }) == ("助手", "建议将 timeout 从 15s 调整为 45s")
    assert extract_message_text({"role": "system", "content": "ignored"}) is None

    long_text = "前面有一大段铺垫背景描述内容" * 5 + "核心关键词TokenRefresh重试策略" + "后面还有一大段收尾总结说明" * 5
    snippet = build_snippet(long_text, "TokenRefresh", radius=16)
    assert "TokenRefresh" in snippet
    assert snippet.startswith("…") and snippet.endswith("…")


def test_search_desktop_messages_across_spaces_and_client_isolation(tmp_path):
    space_a = tmp_path / "space_alpha"
    space_b = tmp_path / "space_beta"
    space_a.mkdir()
    space_b.mkdir()

    prev_client = set_client(CLIENT_DESKTOP)
    try:
        conv_a = Conversation()
        conv_a.add_user("请帮我排查 Redis 连接池耗尽的原因")
        conv_a.add_assistant("检查 Redis 的 max_connections 和连接泄漏位置，特别是连接池归还路径")
        save_session(str(space_a), "s-redis", conv_a, title="Redis 故障排查")

        conv_b = Conversation()
        conv_b.add_user("如何配置 nginx 反向代理 websocket")
        conv_b.add_assistant("需要开启 Upgrade 和 Connection 头，Redis 不涉及此项")
        save_session(str(space_b), "s-nginx", conv_b, title="Nginx 代理")

        # Terminal-scoped session should NEVER leak into desktop search results.
        set_client(CLIENT_TERMINAL)
        conv_term = Conversation()
        conv_term.add_user("终端独有 Redis 密文记录")
        save_session(str(space_a), "s-term-only", conv_term, title="终端会话")
        set_client(CLIENT_DESKTOP)

        projects = [(space_a, "Alpha"), (space_b, "Beta")]
        hits = search_desktop_messages(projects, "redis 连接池")
        assert len(hits) == 1
        assert hits[0].session_id == "s-redis"
        assert hits[0].project == space_a
        assert hits[0].title == "Redis 故障排查"
        assert "2 处" in hits[0].badge
        assert "连接池" in hits[0].subtitle

        all_redis = search_desktop_messages(projects, "redis")
        sids = {h.session_id for h in all_redis}
        assert sids == {"s-redis", "s-nginx"}
        assert "s-term-only" not in sids

        # Live unsaved in-memory conversation is matched first and deduplicated by session_id.
        live_hits = search_desktop_messages(
            projects,
            "未落盘热词XYZ",
            live_session=(space_a, "", "当前草稿会话", (("你", "这是一条未落盘热词XYZ测试"),)),
        )
        assert len(live_hits) == 1
        assert live_hits[0].title == "当前草稿会话"
        assert "未落盘热词XYZ" in live_hits[0].subtitle
    finally:
        set_client(prev_client)


# ── Rail layout, Chat anchor, Plugin & Usage badges ─────────────────────────


def test_rail_three_zone_layout_and_chat_anchor_when_collapsed(window, monkeypatch):
    from codepulse.desktop.automation import desktop_automation
    from PySide6.QtCore import QThreadPool

    monkeypatch.setattr(desktop_automation, "call", lambda *_a: {"tasks": [], "runs": []})
    rail = window.left_rail

    # 2 · 2 · 3 vertical ordering:
    # chat -> search -> top_divider -> inbox -> runtime -> divider -> schedules -> plugins -> usage
    ys = [
        rail.chat_button.y(),
        rail.search_button.y(),
        rail.top_divider.y(),
        rail.inbox_button.y(),
        rail.runtime_button.y(),
        rail.divider.y(),
        rail.schedules_button.y(),
        rail.plugins_button.y(),
        rail.usage_button.y(),
    ]
    assert ys == sorted(ys) and len(set(ys)) == len(ys)

    # Chat icon is highlighted by default when on chat destination.
    assert window.active_destination() == "chat"
    assert rail.chat_button.isChecked()
    assert not rail.search_button.isChecked()

    # Collapse sidebar, visit Schedules, then click Chat button to return cleanly to chat.
    window._toggle_sidebar()
    settle(window)
    assert window.navigation_sidebar.is_collapsed()

    QTest.mouseClick(rail.schedules_button, Qt.MouseButton.LeftButton)
    settle(window)
    assert window.active_destination() == "schedules"
    assert rail.schedules_button.isChecked()
    assert not rail.chat_button.isChecked()

    QTest.mouseClick(rail.chat_button, Qt.MouseButton.LeftButton)
    settle(window)
    assert window.active_destination() == "chat"
    assert window.main_stack.currentWidget() is window.chat_panel
    assert rail.chat_button.isChecked()
    assert not rail.schedules_button.isChecked()

    # Clicking Chat button again while already on chat keeps it checked.
    QTest.mouseClick(rail.chat_button, Qt.MouseButton.LeftButton)
    settle(window)
    assert window.active_destination() == "chat"
    assert rail.chat_button.isChecked()

    QThreadPool.globalInstance().waitForDone(3000)


def test_plugin_update_badge_and_usage_quota_summary(window):
    fake_store = SimpleNamespace(
        list_installed=lambda: [SimpleNamespace(id="demo.ext", version="1.0.0")],
    )
    fake_entry_new = MarketplaceEntry(
        id="demo.ext",
        name="Demo Ext",
        version="1.2.0",
        description="demo",
        download_url="https://example.com/demo.zip",
    )
    fake_page = SimpleNamespace(store=fake_store, _remote_market_entries=[fake_entry_new])
    fake_win = SimpleNamespace(_plugins_page=fake_page, _usage_page=None)

    tone, tip = plugin_badge_status(fake_win)
    assert tone == "accent"
    assert "1 可更新" in tip

    # Same version clears badge.
    fake_page._remote_market_entries = [
        MarketplaceEntry(
            id="demo.ext",
            name="Demo Ext",
            version="1.0.0",
            description="demo",
            download_url="https://example.com/demo.zip",
        )
    ]
    tone_same, tip_same = plugin_badge_status(fake_win)
    assert tone_same is None
    assert tip_same == "插件"

    # Usage today summary + quota alert respects quota_feature privacy gate.
    today_str = date.today().isoformat()
    ev = UsageEvent(
        timestamp=time.time(),
        day=today_str,
        hour=12,
        project_path=str(window.project),
        project_name="Demo",
        session_id="s1",
        model="deepseek-chat",
        provider="deepseek",
        input_tokens=4000,
        output_tokens=1000,
        cached_tokens=0,
        reasoning_tokens=0,
        cost_usd=0.12,
        elapsed_ms=500.0,
    )
    dataset = UsageDataset(
        events=(ev,),
        scanned_at=time.time(),
        today_tokens=5000,
        week_tokens=5000,
        month_tokens=5000,
        all_tokens=5000,
        active_days_total=1,
        current_streak=1,
        longest_streak=1,
        first_day=today_str,
        heatmap_days={today_str: 5000},
        session_titles={},
    )
    fake_usage_win = SimpleNamespace(_usage_page=SimpleNamespace(_dataset=dataset))

    prev_enabled = quota_feature.is_enabled()
    invalidate_quota_cache(None)
    try:
        _store_cache(
            "deepseek-test",
            {"status": "ok", "remainingPct": 8.0, "providerName": "DeepSeek"},
            ttl=300.0,
        )
        # Disabled quota plugin must NOT surface quota badge/note.
        quota_feature.set_enabled(False)
        u_tone_off, u_tip_off = usage_badge_status(fake_usage_win)
        assert u_tone_off is None
        assert "今日 5.0K" in u_tip_off
        assert "DeepSeek" not in u_tip_off

        # Enabled quota plugin surfaces danger/warning tone + note.
        quota_feature.set_enabled(True)
        q_tone, q_note = cached_quota_alert_summary()
        assert q_tone == "danger"
        assert "DeepSeek" in q_note and "8%" in q_note

        u_tone_on, u_tip_on = usage_badge_status(fake_usage_win)
        assert u_tone_on == "danger"
        assert "今日 5.0K" in u_tip_on
        assert "DeepSeek 剩余 8%" in u_tip_on

        invalidate_quota_cache(None)
        _store_cache(
            "deepseek-test",
            {"status": "local_budget", "remainingPct": 16.0, "providerName": "OpenRouter"},
            ttl=300.0,
        )
        u_tone_warn, u_tip_warn = usage_badge_status(fake_usage_win)
        assert u_tone_warn == "warning"
        assert "OpenRouter 剩余 16%" in u_tip_warn
    finally:
        invalidate_quota_cache(None)
        quota_feature.set_enabled(prev_enabled)


# ── Command Palette UI, Keyboard Navigation, Cross-Space Jump & Shortcuts ──


def test_command_palette_search_scopes_navigation_and_jump(window):
    space = window.project / "palette_space"
    space.mkdir()
    conv = Conversation()
    conv.add_user("请分析一下 Kafka 消费者积压告警")
    conv.add_assistant("建议先检查 consumer lag 和分区再均衡日志")
    save_session(str(space), "s-kafka", conv, title="Kafka 积压排查")
    window.project_registry.add(space)
    window._refresh_sessions()
    settle(window)

    # Collapse sidebar to prove Command Palette works completely standalone.
    window._toggle_sidebar()
    settle(window)
    assert window.navigation_sidebar.is_collapsed()

    # Open via rail search button.
    QTest.mouseClick(window.left_rail.search_button, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    dlg = window._command_palette
    assert dlg is not None and dlg.isVisible()
    assert window.is_command_palette_open()
    assert window.left_rail.search_button.isChecked()

    # Tab cycles scope pills cleanly.
    QTest.keyClick(dlg.search_input, Qt.Key.Key_Tab)
    QApplication.processEvents()
    assert dlg._scope == "messages"
    QTest.keyClick(dlg.search_input, Qt.Key.Key_Tab)
    QApplication.processEvents()
    assert dlg._scope == "sessions"
    QTest.keyClick(dlg.search_input, Qt.Key.Key_Tab)
    QApplication.processEvents()
    assert dlg._scope == "commands"
    QTest.keyClick(dlg.search_input, Qt.Key.Key_Tab)
    QApplication.processEvents()
    assert dlg._scope == "all"

    # Full-text search finds the body-only term "consumer lag" asynchronously.
    dlg.search_input.setText("consumer lag")
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if dlg._message_hits:
            break
        QTest.qWait(25)

    assert len(dlg._message_hits) == 1
    assert dlg._message_hits[0].session_id == "s-kafka"
    assert "consumer lag" in dlg._message_hits[0].subtitle.lower()

    # Down/Up navigation skips non-selectable headers.
    cur_item = dlg.results_list.currentItem()
    assert cur_item is not None and cur_item.data(_HEADER_ROLE) is None
    payload = cur_item.data(_ITEM_ROLE)
    assert payload is not None and payload.session_id == "s-kafka"

    # Pressing Enter activates the message match, closes palette, and opens that session.
    QTest.keyClick(dlg.search_input, Qt.Key.Key_Return)
    settle(window)
    assert not dlg.isVisible()
    assert not window.left_rail.search_button.isChecked()
    assert window.active_destination() == "chat"

    # A cross-project archive opens asynchronously. Verify the actual jump
    # before opening a new palette, since the project switch dismisses overlays.
    deadline = time.monotonic() + 5.0
    while window.session_id != "s-kafka" and time.monotonic() < deadline:
        time.sleep(0.01)
        QApplication.processEvents()
    assert window.project == space and window.session_id == "s-kafka"

    # Theme switching updates palette cleanly.
    window._open_command_palette()
    QApplication.processEvents()
    for mode in (theme.DARK, theme.LIGHT):
        window.apply_theme(mode, smooth=False)
        QApplication.processEvents()
        assert dlg.isVisible()

    # Escape closes palette cleanly.
    QTest.keyClick(dlg.search_input, Qt.Key.Key_Escape)
    QApplication.processEvents()
    assert not dlg.isVisible()
    assert not window.left_rail.search_button.isChecked()


def test_command_palette_custom_shortcut_rebind(window):
    assert any(item["id"] == "commandPalette" and item["keys"] == ["Ctrl", "K"] for item in CUSTOMIZABLE_SHORTCUTS)
    assert window.shortcut_command_palette.key().toString() == "Ctrl+K"
    assert "Ctrl+K" in window.left_rail.search_button.toolTip()

    updated = [dict(item, keys=list(item["keys"])) for item in CUSTOMIZABLE_SHORTCUTS]
    for item in updated:
        if item["id"] == "commandPalette":
            item["keys"] = ["Ctrl", "Shift", "P"]
    save_custom_shortcuts(window._settings, updated)
    apply_window_shortcuts(window)

    assert window.shortcut_command_palette.key().toString() == "Ctrl+Shift+P"
    assert "Ctrl+Shift+P" in window.left_rail.search_button.toolTip()
    assert "Ctrl+Shift+P" in window.window_bar.command_palette_action.text()
