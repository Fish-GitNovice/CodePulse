"""Regression tests for project-open and cold long-session open optimizations."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QSettings, Qt, QThreadPool
from PySide6.QtWidgets import QApplication

from codepulse import session_cache, sessions
from codepulse.agent import ToolEvent, ToolPhase
from codepulse.conversation import Conversation
from codepulse.desktop import desktop_glass
from codepulse.desktop.chat.desktop_chat import ChatMessage
from codepulse.llm import Message, ToolResultBlock, ToolUseBlock
from codepulse.prompt import environment as prompt_env
from codepulse.tool import Result


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    return app


def test_environment_system_name_caches_platform_system(monkeypatch):
    calls = []
    monkeypatch.setattr(prompt_env, "_SYSTEM_NAME_CACHE", None)
    monkeypatch.setattr(prompt_env.sys, "platform", "linux")
    monkeypatch.setattr(prompt_env.platform_module, "system", lambda: calls.append(1) or "Linux")
    assert prompt_env._system_name() == "Linux"
    assert prompt_env._system_name() == "Linux"
    assert len(calls) == 1


def test_feed_file_skips_obsolete_pre_compact_lines_with_exact_parity(tmp_path):
    sessions.set_client(sessions.CLIENT_DESKTOP)
    archive = tmp_path / "conversation.jsonl"
    padding = "x" * 40_000
    records = [
        {"role": "user", "content": "第一个问题：帮我分析性能", "ts": 100.0, "model": "m1", "provider": "p1"},
    ]
    for i in range(10):
        records.append({
            "role": "assistant",
            "content": f"中间步骤 {i} {padding}",
            "ts": 101.0 + i,
            "model": "m1",
            "provider": "p1",
        })
    records.append({
        "type": "compact",
        "messages": [
            {"role": "user", "content": "<context-summary>摘要</context-summary>"},
            {"role": "assistant", "content": "收到摘要"},
        ],
        "ts": 200.0,
        "model": "m2",
        "provider": "p2",
    })
    records.append({
        "role": "user",
        "content": "继续下一步",
        "ts": 201.0,
        "model": "m2",
        "provider": "p2",
    })
    archive.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", encoding="utf-8")
    assert archive.stat().st_size >= 256 * 1024

    fast = sessions._ArchiveReplay()
    fast.feed_file(archive)

    exact = sessions._ArchiveReplay()
    with archive.open("rb") as handle:
        for raw in handle:
            exact.feed(raw)

    assert [m.content for m in fast.messages] == [m.content for m in exact.messages]
    assert fast.fallback_title == exact.fallback_title == "第一个问题：帮我分析性能"
    assert fast.model == exact.model == "m2"
    assert fast.provider == exact.provider == "p2"
    assert fast.updated == exact.updated == 201.0


def test_defer_cache_writes_delays_disk_serialization(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEPULSE_CACHE_DIR", str(tmp_path / "cache"))
    sessions.set_client(sessions.CLIENT_DESKTOP)
    project = tmp_path / "proj"
    project.mkdir()
    conv = Conversation.from_messages([Message(role="user", content="hello"), Message(role="assistant", content="world")])
    sessions.save_session(str(project), "s-defer", conv, title="hello")
    session_cache.forget(str(sessions.sessions_dir(project)), "s-defer")

    pending = []
    with sessions.defer_cache_writes(pending):
        meta, loaded = sessions.load_session(str(project), "s-defer")
    assert meta.title == "hello"
    assert len(loaded.history) == 2
    assert len(pending) == 1
    assert session_cache.read(str(sessions.sessions_dir(project)), "s-defer", session_cache.STATE,
                              sessions.get_session_file_path(project, "s-defer")) is None

    sessions.flush_deferred_cache_writes(pending)
    assert session_cache.read(str(sessions.sessions_dir(project)), "s-defer", session_cache.STATE,
                              sessions.get_session_file_path(project, "s-defer")) is not None


def test_list_sessions_fast_uncached_preview_and_deferred_list(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEPULSE_CACHE_DIR", str(tmp_path / "cache"))
    sessions.set_client(sessions.CLIENT_DESKTOP)
    project = tmp_path / "proj"
    project.mkdir()
    conv = Conversation.from_messages([
        Message(role="user", content="长会话测试标题"),
        Message(role="assistant", content="响应内容 " * 10_000),
    ])
    sessions.save_session(str(project), "big-1", conv)
    session_cache.forget(str(sessions.sessions_dir(project)), "big-1")
    sessions._LAST_META.clear()
    sessions._listed_jsonl_meta.cache_clear()

    deferred = []
    metas = sessions.list_sessions(str(project), fast_uncached_bytes=64 * 1024, deferred=deferred)
    assert len(metas) == 1
    assert metas[0].title == "长会话测试标题"
    assert len(deferred) == 1


def test_multi_segment_footer_does_not_materialize_deferred_history(qapp):
    head = ChatMessage("assistant", "", historical=True)
    head.stream.begin_history()
    head.stream.tool(ToolEvent("t1", "read", {"path": "a.py"}, ToolPhase.END, Result("ok"), "completed"), immediate=False)
    head.stream.replaying_history = False
    head.stream.flush()

    tail = ChatMessage("assistant", "", historical=True, suppress_footer=False)
    tail.turn_head = head
    head.turn_segments.append(tail)
    tail.suppress_footer = False

    assert head.activity is not None and head.activity._deferred_stream is not None
    tail._apply_footer()
    # Checking copyability for the tail segment must not materialize head's hidden widgets.
    assert head.activity._deferred_stream is not None
    assert head.activity._records == {}
    head.deleteLater()
    tail.deleteLater()


def test_project_open_defers_worktree_probe_and_deduplicates_session_scans(qapp, tmp_path, monkeypatch):
    from codepulse.desktop.chat import desktop_conversations

    monkeypatch.setenv("CODEPULSE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "home"))
    sessions.set_client(sessions.CLIENT_DESKTOP)

    general = tmp_path / "general"
    general.mkdir()
    proj = tmp_path / "repo"
    (proj / ".git").mkdir(parents=True)

    scan_calls = []
    orig_list = desktop_conversations.list_sessions

    def spy_list(cwd, **kwargs):
        scan_calls.append(cwd)
        return orig_list(cwd, **kwargs)

    monkeypatch.setattr(desktop_conversations, "list_sessions", spy_list)
    monkeypatch.setattr(
        desktop_glass,
        "load",
        lambda *_a, **_kw: SimpleNamespace(providers=[SimpleNamespace(name="local", model="offline")]),
    )
    monkeypatch.setattr(
        desktop_glass.SilverDesktopApp,
        "_make_settings",
        staticmethod(lambda: QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)),
    )
    monkeypatch.setattr(desktop_glass.SilverDesktopApp, "_general_chat_project", staticmethod(lambda: general))
    monkeypatch.setattr(desktop_glass.SilverDesktopApp, "_background_storage_dir", staticmethod(lambda: tmp_path / "bg"))

    git_calls = []
    fake_mgr = SimpleNamespace(current_session=lambda: None)
    from codepulse import worktree_adapter
    monkeypatch.setattr(worktree_adapter, "open_manager", lambda p: (git_calls.append(p), fake_mgr)[1])

    win = desktop_glass.SilverDesktopApp(general)
    try:
        win.user_config_path = tmp_path / "missing.yaml"
        win.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        win.show()
        qapp.processEvents()

        # Initial startup scans only once per project path.
        assert len(scan_calls) == 1
        scan_calls.clear()

        win._set_project(proj, opened=True)
        # Worktree probe must not block _set_project synchronously; it lands via background signal.
        assert win.worktree_manager is None
        assert len(scan_calls) <= 2  # at most 1 scan per known project (proj + general)

        # Pump events until async worktree probe lands.
        for _ in range(50):
            qapp.processEvents()
            if win.worktree_manager is fake_mgr:
                break
        assert win.worktree_manager is fake_mgr
        assert len(git_calls) == 1
    finally:
        win.close()
        QThreadPool.globalInstance().waitForDone(3000)
        win.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()


def test_overview_controller_defers_render_when_closed_on_session_switch(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv("CODEPULSE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "home"))
    sessions.set_client(sessions.CLIENT_DESKTOP)

    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.setattr(
        desktop_glass,
        "load",
        lambda *_a, **_kw: SimpleNamespace(providers=[SimpleNamespace(name="local", model="offline")]),
    )
    monkeypatch.setattr(
        desktop_glass.SilverDesktopApp,
        "_make_settings",
        staticmethod(lambda: QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)),
    )
    monkeypatch.setattr(desktop_glass.SilverDesktopApp, "_general_chat_project", staticmethod(lambda: tmp_path / "general"))
    monkeypatch.setattr(desktop_glass.SilverDesktopApp, "_background_storage_dir", staticmethod(lambda: tmp_path / "bg"))

    win = desktop_glass.SilverDesktopApp(proj)
    win.user_config_path = tmp_path / "missing.yaml"
    win.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    win.show()
    qapp.processEvents()

    call = ToolUseBlock("c1", "read", {"path": "a.py"})
    win.conversation = Conversation.from_messages([
        Message(role="user", content="check"),
        Message(role="assistant", content="", tool_uses=[call]),
        Message(role="user", content="", tool_results=[ToolResultBlock("c1", "ok")]),
        Message(role="assistant", content="done"),
    ])
    win.overview_controller.close_panel()
    assert not win.overview_controller.is_docked_visible()
    assert not win.overview_controller.is_floating_visible()

    win.overview_store.on_session_changed(refresh_diff=False)
    assert win.overview_controller._content_dirty is True
    assert win.overview_controller.content._tool_rows == []

    win.overview_controller.show_floating()
    assert win.overview_controller._content_dirty is False
    assert len(win.overview_controller.content._tool_rows) == 1

    win.close()
    QThreadPool.globalInstance().waitForDone(3000)
    win.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def test_hidden_file_workspace_defers_palette_until_opened(qapp, tmp_path, monkeypatch):
    from codepulse.desktop import desktop_glass

    monkeypatch.setenv("CODEPULSE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "home"))
    sessions.set_client(sessions.CLIENT_DESKTOP)

    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.setattr(
        desktop_glass,
        "load",
        lambda *_a, **_kw: SimpleNamespace(providers=[SimpleNamespace(name="offline", model="benchmark")]),
    )
    monkeypatch.setattr(
        desktop_glass.SilverDesktopApp,
        "_make_settings",
        staticmethod(lambda: QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)),
    )
    monkeypatch.setattr(desktop_glass.SilverDesktopApp, "_general_chat_project", staticmethod(lambda: tmp_path / "general"))
    monkeypatch.setattr(desktop_glass.SilverDesktopApp, "_background_storage_dir", staticmethod(lambda: tmp_path / "bg"))

    win = desktop_glass.SilverDesktopApp(proj)
    win.user_config_path = tmp_path / "missing.yaml"
    assert getattr(win.file_workspace, "_palette_pending", False) is True
    assert win.file_workspace.styleSheet() == ""

    win.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    win.show()
    qapp.processEvents()
    assert getattr(win.file_workspace, "_palette_pending", False) is True

    win.file_workspace.set_open(True)
    qapp.processEvents()
    assert getattr(win.file_workspace, "_palette_pending", False) is False
    assert "#fileWorkspace" in win.file_workspace.styleSheet()

    win.close()
    QThreadPool.globalInstance().waitForDone(3000)
    win.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()
