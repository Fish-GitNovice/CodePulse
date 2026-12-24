"""Phase 3 tests: DesktopRuns budget/eviction/re-entrancy/lease/usage & TUI terminal states."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

from PySide6.QtCore import QObject

from codepulse.agent.contracts import Event, ToolEvent, ToolPhase
from codepulse.agent.types import RetryStatus
from codepulse.conversation import Conversation
from codepulse.desktop import desktop_events as events
from codepulse.desktop.chat.desktop_runs import DesktopRuns, SessionRun
from codepulse.desktop.chat.desktop_session_cache import session_key
from codepulse.desktop.desktop_glass_turns import _GlassTurnsMixin
from codepulse.llm import ToolResultBlock, ToolUseBlock
from codepulse.session.lease import SessionLease
from codepulse.tool import Result
from codepulse.tui import stream as tui_stream


def _make_scope(project, session_id="s1", generation=1, turn_id=1):
    ident = SimpleNamespace(
        project=project,
        session_id=session_id,
        generation=generation,
        turn_id=turn_id,
    )
    return ident, events.EventScope.session(ident)


def _make_controller(project, session_id="s1", conversation=None):
    conv = conversation or Conversation()
    ident, _ = _make_scope(project, session_id)
    saved = []

    class FakeController:
        def __init__(self):
            self.project = project
            self.session_id = session_id
            self.conversation = conv
            self.identity = ident
            self.writer = None
            self.closed = False
            self.released = False
            self.turn_id = 1

        def save_stats(self, *, usage=None, compactions=None, last_input=None):
            saved.append((usage, compactions, last_input))

        def release_finished(self):
            self.released = True

        def close(self):
            self.closed = True

        def discard(self):
            self.closed = True

    ctrl = FakeController()
    return ctrl, saved


def _make_window(tmp_path):
    statuses = []
    persisted = []

    def enqueue_persist(fn, *args, **kwargs):
        persisted.append((fn, args, kwargs))
        fn(*args, **kwargs)

    conv = Conversation()
    view = SimpleNamespace(
        _view_conversation=conv,
        _view_key=None,
        _view_metadata=None,
        _view_archive_version=None,
        _view_history_version=None,
        _draining=False,
        _sync_running_rows=lambda: None,
        _needs_session_list_refresh=lambda *_a, **_kw: False,
        schedule_turn_end_refresh=lambda: None,
        _activate_page=lambda *_a, **_kw: None,
        _restore_cached_scroll=lambda *_a, **_kw: None,
        _hydrate_archived_telemetry=lambda: None,
        session_cache=SimpleNamespace(pages={}),
        session_states={},
    )
    w = SimpleNamespace(
        project=tmp_path,
        session_id="s1",
        conversation=conv,
        conversation_view=view,
        project_registry=SimpleNamespace(touch_activity=lambda *_a, **_kw: None),
        _set_status=lambda msg, timeout_ms=0: statuses.append(msg),
        _enqueue_persist=enqueue_persist,
        _refresh_sessions=lambda: None,
        _cancel_message_edit=lambda: None,
        _render_conversation=MagicMock(),
        _sync_pending_messages=lambda: None,
        _input_changed=lambda: None,
        _set_chat_title=lambda *_a: None,
        _set_chat_mode=lambda *_a: None,
        _refresh_attachments=lambda: None,
        _reload_skill_commands=lambda: None,
        _refresh_usage=lambda: None,
        _keep_animating=lambda: None,
        _drain=lambda: None,
        _current_session_title=lambda: "测试会话",
        _provider_window=lambda: 100000,
        _model_config_path=lambda: tmp_path / "cfg.yaml",
        _effective_provider_config=lambda c: c,
        worker_loop=lambda: None,
        messages=SimpleNamespace(bind=lambda: SimpleNamespace(put=lambda _item: None)),
        providers=[SimpleNamespace(name="p", model="m")],
        provider_index=0,
        goal_text="",
        _editing_message=None,
        _pending_prompt=None,
        _attached_files={},
        _attached_images={},
        _popped_image_keys=set(),
        plan_mode=False,
        permission_menu=SimpleNamespace(setEnabled=lambda _v: None),
        transcript=SimpleNamespace(
            set_busy=lambda _v: None,
            current=None,
            start_message=lambda _role: SimpleNamespace(
                role="assistant", suppress_footer=False, set_generating=lambda _v: None, _refresh_footer=lambda: None
            ),
            start_activity=lambda _t: None,
        ),
        input=SimpleNamespace(clear=lambda: None),
        session_controller=None,
        busy=False,
        _statuses=statuses,
        _persisted=persisted,
    )
    return w


def test_p1_12_soft_trim_does_not_mutate_originals_and_hard_evict_protects_live_tail(tmp_path):
    w = _make_window(tmp_path)
    conv = Conversation()
    conv.add_user("hello")
    ctrl, _ = _make_controller(tmp_path, "s1", conv)
    w.session_controller = ctrl
    scope = events.EventScope.session(ctrl.identity)
    runner = SimpleNamespace(session_controller=ctrl, _cancel_requested=MagicMock(), cancel=lambda: None)
    run = SessionRun(runner=runner, title="t")
    runs = DesktopRuns(w)
    runs.PENDING_SOFT_BYTES = 1500
    runs.PENDING_HARD_BYTES = 5000
    runs.runs[session_key(tmp_path, "s1")] = run

    huge_result = Result("A" * 6000)
    huge_args = {"content": "B" * 6000}
    orig_start = ToolEvent("t1", "write", huge_args, ToolPhase.START)
    orig_end = ToolEvent("t1", "write", huge_args, ToolPhase.END, result=huge_result)

    runs._append_pending(run, events.ModelEvent(Event(iteration=1), scope=scope))
    runs._append_pending(run, events.ModelEvent(Event(tool=orig_start), scope=scope))
    runs._append_pending(run, events.ModelEvent(Event(tool=orig_end), scope=scope))

    # Originals must never be mutated.
    assert len(huge_result.content) == 6000
    assert len(huge_args["content"]) == 6000
    # Replay copies must be trimmed with marker + truncated=True.
    trimmed_end = run.pending[-1].event.tool
    assert "已省略" in trimmed_end.result.content
    assert getattr(trimmed_end.result, "truncated", False) is True
    assert "已省略" in trimmed_end.arguments["content"]

    # Hard cap with uncommitted live tail (no assistant message in history yet): must NOT evict live tail.
    runs._append_pending(run, events.ModelEvent(Event(text="L" * 8000), scope=scope))
    assert any(
        isinstance(item, events.ModelEvent) and item.event.text == "L" * 8000
        for item in run.pending
    )
    assert run.pending_overflowed is False

    # Now commit iteration 1 assistant message in history and start iteration 2 + control event.
    conv.add_assistant("iter 1 done")
    perm = events.PermissionNeeded(SimpleNamespace(tool_name="run"), MagicMock(), MagicMock(), scope=scope)
    runs._append_pending(run, perm)
    runs._append_pending(run, events.ModelEvent(Event(iteration=2), scope=scope))
    runs._append_pending(run, events.ModelEvent(Event(text="LIVE2"), scope=scope))

    assert run.pending_overflowed is True
    # Control event and iteration 2 live tail are preserved.
    assert perm in run.pending
    assert any(
        isinstance(item, events.ModelEvent) and item.event.text == "LIVE2"
        for item in run.pending
    )
    # Iteration 1 huge uncommitted text was evicted.
    assert not any(
        isinstance(item, events.ModelEvent) and item.event.text == "L" * 8000
        for item in run.pending
    )

    # Restore after finish with pending_overflowed=True discards retained page and forces _render_conversation.
    class FakeInput(QObject):
        def clear(self):
            pass

    w.input = FakeInput()
    w._refresh_speed_meter = lambda: None
    w.send_controls = SimpleNamespace(setCurrentWidget=lambda _w: None)
    w.send_button = object()
    w.busy = False
    run.running = False
    disposed = []
    run.page = SimpleNamespace(transcript=SimpleNamespace(deleteLater=lambda: disposed.append(True)))
    w.session_controller = SimpleNamespace(close=lambda: None)
    assert runs.restore(run) is True
    assert disposed == [True]
    w._render_conversation.assert_called_once()


def test_p1_13_prompt_gate_blocked_finishes_cleanly_without_pending_leak(tmp_path):
    w = _make_window(tmp_path)
    ctrl, _ = _make_controller(tmp_path, "s1")
    scope = events.EventScope.session(ctrl.identity)
    lease = MagicMock()
    runner = SimpleNamespace(session_controller=ctrl, _cancel_requested=MagicMock(), cancel=lambda: None)
    run = SessionRun(runner=runner, title="gate-demo", gate={"prompt": "hi"}, lease=lease)
    runs = DesktopRuns(w)
    runs.runs[session_key(tmp_path, "s1")] = run

    blocked = events.ArchiveWaitStopped(cancelled=True)
    handled = runs.route(events.PromptGateDone(blocked, scope=scope))
    assert handled is True
    assert run.running is False
    assert run.waiting is False
    assert run.was_cancelled is True
    assert run.finished_at is not None
    assert len(run.pending) == 0
    lease.release.assert_called_once()
    assert run.lease is None


def test_p1_14_filter_pending_retains_unresolved_live_tool_when_last_hist_is_assistant(tmp_path):
    w = _make_window(tmp_path)
    conv = Conversation()
    conv.add_user("do work")
    conv.add_assistant("calling tools", tool_uses=[ToolUseBlock("done_tool", "read", {})])
    # Only done_tool has a tool_result; live_tool does not.
    conv.add_tool_results([ToolResultBlock("done_tool", "ok")])
    conv.add_assistant("still thinking")
    ctrl, _ = _make_controller(tmp_path, "s1", conv)
    scope = events.EventScope.session(ctrl.identity)
    runner = SimpleNamespace(session_controller=ctrl, _cancel_requested=MagicMock(), cancel=lambda: None)
    run = SessionRun(runner=runner, title="t", running=True)
    run.pending.extend([
        events.ModelEvent(Event(text="old text"), scope=scope),
        events.ModelEvent(Event(tool=ToolEvent("done_tool", "read", {}, ToolPhase.START)), scope=scope),
        events.ModelEvent(Event(tool=ToolEvent("live_tool", "run", {}, ToolPhase.REQUESTED, approval_status="awaiting_approval")), scope=scope),
        events.ModelEvent(Event(tool=ToolEvent("live_start", "edit", {}, ToolPhase.START)), scope=scope),
    ])
    runs = DesktopRuns(w)
    filtered = runs._filter_pending_after_history_render(run)
    tool_ids = [
        item.event.tool.tool_id
        for item in filtered
        if isinstance(item, events.ModelEvent) and item.event.tool is not None
    ]
    assert "live_tool" in tool_ids
    assert "live_start" in tool_ids
    assert "done_tool" not in tool_ids


def test_p2_19_finished_inbox_limit_and_immediate_async_usage_persist(tmp_path):
    w = _make_window(tmp_path)
    runs = DesktopRuns(w)

    # Create 40 finished runs; verify oldest released runs are trimmed beyond 32.
    for idx in range(40):
        sid = f"s{idx}"
        ctrl, saved = _make_controller(tmp_path, sid)
        scope = events.EventScope.session(ctrl.identity)
        runner = SimpleNamespace(session_controller=ctrl, _cancel_requested=MagicMock(), cancel=lambda: None)
        run = SessionRun(
            runner=runner,
            title=f"run-{idx}",
            state=SimpleNamespace(usage=(100, 50, 10, 0), last_input=90),
        )
        run.pending.append(events.ModelEvent(Event(input_tokens=20, output_tokens=5), scope=scope))
        runs.runs[session_key(tmp_path, sid)] = run
        runs.route(events.Finished(scope=scope))
        # Immediately persisted asynchronously on Finished without double-saving on _release_run.
        assert len(saved) == 1
        assert saved[0][0] == (120, 55, 0, 0)
        assert run._usage_persisted is True

    assert len(w._persisted) == 40
    # 4 retained (unreleased) + 32 released = 36 max entries in runs.
    released = [r for r in runs.runs.values() if r.released]
    unreleased = [r for r in runs.runs.values() if not r.released]
    assert len(unreleased) == DesktopRuns.FINISHED_RETAINED
    assert len(released) == DesktopRuns.FINISHED_INBOX_LIMIT
    assert len(runs.runs) == DesktopRuns.FINISHED_RETAINED + DesktopRuns.FINISHED_INBOX_LIMIT
    # Calling close() must not double-persist already persisted runs.
    before_count = len(w._persisted)
    runs.close()
    assert len(w._persisted) == before_count


def test_p2_20_reentrancy_guards_and_start_gate_lease(tmp_path):
    w = _make_window(tmp_path)
    ctrl, _ = _make_controller(tmp_path, "s1")
    w.session_controller = ctrl
    runs = DesktopRuns(w)
    live_runner = SimpleNamespace(session_controller=ctrl, _cancel_requested=MagicMock(), cancel=lambda: None)
    live_run = SessionRun(runner=live_runner, title="live", running=True)
    key = session_key(tmp_path, "s1")
    runs.runs[key] = live_run

    # Re-entrant start() and start_gate() must refuse overwriting live run.
    assert runs.start() is None
    assert runs.runs[key] is live_run
    assert runs.start_gate("hi", (), "hi") is None
    assert runs.runs[key] is live_run

    # Remove live run and hold SessionLease externally: start_gate() must abort cleanly.
    runs.runs.pop(key)
    external = SessionLease.acquire(tmp_path, "s1", client="desktop-web", run_id="web-1")
    try:
        w.busy = True
        w._pending_prompt = ("hi", "hi", True, "", {}, {})
        assert runs.start_gate("hi", (), "hi") is None
        assert w.busy is False
        assert w._pending_prompt is None
        assert any("desktop-web" in msg for msg in w._statuses)
    finally:
        external.release()

    # Team resume guard when busy.
    class FakeGlass(_GlassTurnsMixin):
        pass

    fg = FakeGlass()
    fg.busy = True
    fg._pending_team_messages = []
    fg._require_configured_provider = MagicMock(return_value=True)
    fg._resume_turn_for_team("team result")
    assert fg._pending_team_messages == ["team result"]
    fg._require_configured_provider.assert_not_called()


def test_t15_tui_consume_stream_preserves_error_outcome_and_cancelled(tmp_path, monkeypatch):
    def make_fake_app(stream_events):
        notices = []
        calls = []

        class FakeLog:
            def finish_typing(self):
                pass

            def write(self, _block):
                pass

            def reset_typing(self):
                pass

        class FakeController:
            async def flush_checkpoints(self):
                pass

            def create_agent(self, *_a, **_kw):
                return SimpleNamespace(pending_clarification=None)

            async def run(self, _agent, mode="normal"):
                for ev in stream_events:
                    if isinstance(ev, BaseException):
                        raise ev
                    yield ev

        app = SimpleNamespace(
            session_controller=FakeController(),
            agent_system_prompt=lambda: "sys",
            team_mgr=None,
            coordinator_mode=False,
            provider=SimpleNamespace(name="p", model="m"),
            registry=object(),
            version="0",
            effective_cwd=lambda: str(tmp_path),
            cwd=tmp_path,
            session_id="s1",
            preferences=SimpleNamespace(max_iterations=5),
            permission_engine=None,
            permission_prompt=None,
            on_loop_complete=None,
            active_skills=[],
            hook_engine=None,
            team_tool_filter=None,
            summary_provider=None,
            active_cwd="",
            turn_mode="normal",
            _session_closing=False,
            turn_iteration=0,
            first_output_at=None,
            cur_reply="",
            total_input_tokens=0,
            turn_input_tokens=0,
            input_tokens=0,
            output_tokens=0,
            total_output_tokens=0,
            turn_output_tokens=0,
            cache_read=0,
            cache_write=0,
            query_one=lambda *_a, **_kw: FakeLog(),
            show_notice=lambda msg, kind="": notices.append((msg, kind)),
            _update_context_meter=lambda: None,
            refresh_streaming_view=lambda: None,
            append_thinking=lambda _t: None,
            append_reply=lambda t: calls.append(("reply", t)),
            commit_reply=lambda: None,
            show_tool=lambda _t: None,
            finish_tool=lambda _t: None,
            finish_with_error=lambda err: calls.append(("error", str(err))),
            finish_with_success=lambda animate=True: calls.append(("success", animate)),
            finish_with_cancelled=lambda: calls.append(("cancelled",)),
        )
        return app, calls, notices

    monkeypatch.setattr("codepulse.model_scope.execution_source", lambda _app: "test")

    # 1. Event(err=...) followed by Event(done=True) must finish with error.
    app, calls, _ = make_fake_app([Event(err=RuntimeError("boom")), Event(done=True)])
    asyncio.run(tui_stream.consume_stream(app))
    assert calls == [("error", "boom")]

    # 2. RetryStatus without notice emits amber retry notice.
    app, calls, notices = make_fake_app([
        Event(retry=RetryStatus(reason="timeout", attempt=1, limit=3)),
        Event(done=True, outcome="answered"),
    ])
    asyncio.run(tui_stream.consume_stream(app))
    assert any(kind == "retry" and "1/3" in msg for msg, kind in notices)
    assert calls == [("success", True)]

    # 3. display_outcome surfaces blocked / partial on answered + task_status.
    app, calls, notices = make_fake_app([Event(done=True, outcome="answered", task_status="blocked")])
    asyncio.run(tui_stream.consume_stream(app))
    assert calls == [("success", True)]
    assert any("受阻" in msg for msg, _ in notices)

    app, calls, notices = make_fake_app([Event(done=True, outcome="answered", task_status="partial")])
    asyncio.run(tui_stream.consume_stream(app))
    assert calls == [("success", True)]
    assert any("部分完成" in msg for msg, _ in notices)

    # 4. stop_reason == "cancelled" and CancelledError route to finish_with_cancelled.
    app, calls, _ = make_fake_app([Event(done=True, stop_reason="cancelled")])
    asyncio.run(tui_stream.consume_stream(app))
    assert calls == [("cancelled",)]

    app, calls, _ = make_fake_app([asyncio.CancelledError()])
    asyncio.run(tui_stream.consume_stream(app))
    assert calls == [("cancelled",)]


def test_tui_finish_with_cancelled_writes_notice_without_elapsed_footer(monkeypatch, tmp_path):
    from codepulse.config import ProviderConfig
    from codepulse.llm import StreamEnd, TextDelta
    from codepulse.tool import new_default_registry
    from codepulse.tui.app import CodePulseApp
    from codepulse.tui.transcript import Transcript

    class FakeProvider:
        name = "offline"
        model = "test"
        context_window = 100_000

        async def stream(self, *_a, **_kw):
            yield TextDelta("partial")
            yield StreamEnd()

    async def check():
        monkeypatch.setattr("codepulse.tui.app.new_provider", lambda _cfg: FakeProvider())
        cfg = ProviderConfig("offline", "openai", "unused", "test")
        app = CodePulseApp([cfg], registry=new_default_registry(tmp_path))
        async with app.run_test(size=(100, 30)) as pilot:
            app.cur_reply = "partial reply"
            app.finish_with_cancelled()
            await pilot.pause()
            log = app.query_one("#log", Transcript)
            texts = "\n".join(str(b.content) for b in log.query(".transcript-block"))
            assert "已取消本轮回复" in texts
            assert "Worked for" not in texts
            assert app.stream_task is None

    asyncio.run(check())
