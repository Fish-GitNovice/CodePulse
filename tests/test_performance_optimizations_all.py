"""Regression tests covering all 13 codebase performance & stutter fixes."""
from __future__ import annotations

import asyncio
import gc
import json
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QObject, QPoint, Qt
from PySide6.QtWidgets import QApplication, QWidget

from codepulse import history as prompt_history
from codepulse import sessions
from codepulse.metrics import TurnMetrics
from codepulse.config import MCPServerConfig
from codepulse.desktop import desktop_glass
from codepulse.desktop.chat import desktop_chat_code
from codepulse.desktop.chat.desktop_chat import ChatMessage, ChatTranscript, TranscriptBuilder, _StagedTranscriptPage
from codepulse.desktop.shell.desktop_background_tasks import BackgroundTaskBoard
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_theme_transition import ThemeReveal, live_media_rects
from codepulse.desktop.workspace.desktop_workspace_terminal import WorkspaceTerminal
from codepulse.mcp.client import _HTTPTransport
from codepulse.preferences import Preferences
from codepulse.request_trace import TurnTrace
from codepulse.tool import web
from codepulse.tui.typewriter import TypingReply, TypingText


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    return app


def test_turn_trace_keeps_single_stream_and_turn_metrics_avoids_fsync(tmp_path, monkeypatch):
    fsync_calls = []
    monkeypatch.setattr("os.fsync", lambda fd: fsync_calls.append(fd))

    trace = TurnTrace(tmp_path, turn_id="turn-1")
    trace.write("start", step=1)
    stream_first = trace._stream
    assert stream_first is not None
    trace.write("delta", step=2)
    assert trace._stream is stream_first
    trace.close()
    assert trace._stream is None
    lines = [json.loads(line) for line in trace.path.read_text(encoding="utf-8").splitlines()]
    assert [row["event"] for row in lines] == ["start", "delta"]

    metrics = TurnMetrics(tmp_path, "turn-1")
    metrics.observe("tool", {"duration_ms": 12, "is_error": False})
    metrics._save()
    assert (tmp_path / metrics.filename).exists()
    assert fsync_calls == []


def test_prompt_history_append_memory_and_title_override_cache(tmp_path, monkeypatch):
    fsync_calls = []
    monkeypatch.setattr("os.fsync", lambda fd: fsync_calls.append(fd))
    hist, changed = prompt_history.append_memory(["first"], "second")
    assert changed and hist == ["first", "second"]
    prompt_history.save(tmp_path, hist)
    assert prompt_history.load(tmp_path) == ["first", "second"]
    assert fsync_calls == []

    meta = tmp_path / "metadata.json"
    meta.write_text(json.dumps({"title": "Initial Title"}), encoding="utf-8")
    sessions._read_title_override_cached.cache_clear()
    assert sessions._read_title_override(meta) == "Initial Title"
    hits_before = sessions._read_title_override_cached.cache_info().hits
    assert sessions._read_title_override(meta) == "Initial Title"
    assert sessions._read_title_override_cached.cache_info().hits == hits_before + 1

    meta.write_text(json.dumps({"title": "Updated Title Longer"}), encoding="utf-8")
    assert sessions._read_title_override(meta) == "Updated Title Longer"


def test_http_and_mcp_clients_are_pooled_and_closed():
    async def run():
        c1, p1 = web._get_provider_client(trust_env=False)
        c2, p2 = web._get_provider_client(trust_env=False)
        assert p1 and p2 and c1 is c2
        k1, pk1 = web._get_pinned_client("example.com", "93.184.216.34")
        k2, pk2 = web._get_pinned_client("example.com", "93.184.216.34")
        assert pk1 and pk2 and k1 is k2
        await c1.aclose()
        await k1.aclose()

        transport = _HTTPTransport(MCPServerConfig(name="srv", type="http", url="https://example.invalid/mcp"))
        mc1 = transport._ensure_client()
        mc2 = transport._ensure_client()
        assert mc1 is mc2 and not mc1.is_closed
        await transport.close()
        assert mc1.is_closed and transport._client is None

    asyncio.run(run())


def test_staged_transcript_page_avoids_reparent_and_iter_prepare_preserves_existing_rows(qapp):
    chat = ChatTranscript()
    chat.resize(680, 420)
    chat.apply_appearance(Preferences())

    stage = _StagedTranscriptPage(chat)
    assert isinstance(chat, TranscriptBuilder)
    assert isinstance(stage, TranscriptBuilder)
    m1 = stage.start_message("user", "Earlier prompt", historical=True)
    m2 = stage.start_message("assistant", "Earlier reply", historical=True)
    m2.stream.finish()
    assert m1.parentWidget() is chat.content
    assert m2.parentWidget() is chat.content

    set_parent_calls = []
    orig_set_parent = QWidget.setParent

    def checked_set_parent(self, *args, **kwargs):
        set_parent_calls.append(self)
        return orig_set_parent(self, *args, **kwargs)

    m1.setParent = lambda *a, **k: checked_set_parent(m1, *a, **k)
    m2.setParent = lambda *a, **k: checked_set_parent(m2, *a, **k)

    tail = chat.start_message("user", "Tail prompt", historical=True)
    chat.prepend_history(stage)
    assert set_parent_calls == []
    assert chat.messages == [m1, m2, tail]

    from codepulse.desktop.chat.desktop_conversations import DesktopConversationView

    owner = SimpleNamespace(window=SimpleNamespace(show_thinking=True))
    with pytest.raises(TypeError, match="TranscriptBuilder"):
        list(DesktopConversationView._iter_build_conversation(
            owner, transcript=SimpleNamespace(), conversation=SimpleNamespace(history=[]),
        ))

    chat.close()
    chat.deleteLater()


def test_gc_freeze_and_theme_transition_skip_deferred_subtrees(qapp):
    try:
        desktop_glass.freeze_startup_gc()
        assert gc.get_freeze_count() > 0
    finally:
        gc.unfreeze()

    win = QWidget()
    deferred = QWidget(win)
    deferred.setProperty("_codepulseDeferredTheme", True)
    deferred.hide()
    inside = QWidget(deferred)
    inside.setGeometry(0, 0, 100, 30)
    inside.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
    inside.theme_live_surface = lambda: True

    live_chrome = QWidget(win)
    live_chrome.setGeometry(0, 0, 100, 40)
    live_chrome.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
    live_chrome.theme_live_surface = lambda: True

    win.resize(400, 300)
    win.show()
    qapp.processEvents()
    try:
        rects = live_media_rects(win)
        assert len(rects) == 1 and rects[0].width() == 100
        reveal = ThemeReveal(win, theme.LIGHT, QPoint(10, 10))
        reveal._refresh_opaque_children()
        assert live_chrome in reveal._opaque_children
        assert inside not in reveal._opaque_children
        deferred.show()
        qapp.processEvents()
        assert len(live_media_rects(win)) == 2
        reveal._refresh_opaque_children()
        assert inside in reveal._opaque_children
        reveal.close()
    finally:
        win.close()
        win.deleteLater()


def test_terminal_render_skips_unchanged_screen_and_background_poller_idles(qapp, tmp_path):
    host = type("Host", (QObject,), {})()
    host.project = tmp_path
    host.session_id = "s-test"
    owner = SimpleNamespace(host=host)
    term = WorkspaceTerminal(owner)
    try:
        term.stream.feed("hello\r\nworld\r\n")
        term._render()
        assert not term.screen.dirty
        sig = term._last_render_sig
        # Calling _render again without new PTY bytes or cursor move returns cleanly with unchanged sig.
        term._render()
        assert term._last_render_sig == sig
    finally:
        term.shutdown()
        term.deleteLater()

    board = BackgroundTaskBoard(host)
    try:
        board.refresh()
        assert not board._poller.isActive()
    finally:
        board._poller.stop()


def test_chat_links_fast_path_and_tui_typewriter_reuse(qapp, tmp_path):
    calls = []
    assert desktop_chat_code.link_matches("plain prose without dots or slashes", resolve=lambda tok: calls.append(tok)) == []
    assert calls == []

    target = tmp_path / "report.md"
    target.write_text("# ok", encoding="utf-8")
    row = ChatMessage("assistant", "")
    row.artifact_root = tmp_path
    row.set_generating(True)
    row._append_markdown("See report.md for details.\n", done=True, live=True)
    assert "report.md" in getattr(row, "_deferred_relative_tokens", set())
    row.set_generating(False)
    assert not row._deferred_relative_tokens
    row.deleteLater()

    reply = TypingReply()
    reply.append("hello world")
    reply.visible = 5
    first_blocks = list(reply.__rich_console__(None, None))
    reply.visible = 8
    second_blocks = list(reply.__rich_console__(None, None))
    assert first_blocks[0] is second_blocks[0]

    thinking = TypingText(thinking=True)
    thinking.append("line one\nline two")
    thinking.visible = 8
    t1 = "".join(t.plain for t in thinking.__rich_console__(None, None))
    thinking.visible = 17
    t2 = "".join(t.plain for t in thinking.__rich_console__(None, None))
    assert "line one" in t1 and "line two" in t2


def test_shared_web_profile_reuses_per_security_tier(qapp):
    from codepulse.desktop.workspace.desktop_workspace_browser import shared_web_profile

    p_preview_a = shared_web_profile(loopback_only=False)
    p_preview_b = shared_web_profile(loopback_only=False)
    p_browser_a = shared_web_profile(loopback_only=True)
    p_browser_b = shared_web_profile(loopback_only=True)
    assert p_preview_a is p_preview_b
    assert p_browser_a is p_browser_b
    assert p_preview_a is not p_browser_a
