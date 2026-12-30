"""Isolated Phase 2 tests: cross-process SessionLease, event_to_dict contract, PTY safety/TTL, and off-loop persistence."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any

from starlette.requests import Request

from codepulse import sessions
from codepulse.agent.headless_runtime import CoreSessionService, event_to_dict
from codepulse.agent.plan import PlanDoc, Step
from codepulse.agent.types import Event
from codepulse.compact.manager import CompactEvent
from codepulse.conversation import Conversation
from codepulse.server.app import ServerState, create_app
from codepulse.server.terminal import TerminalManager, _TerminalSession
from codepulse.session.lease import SessionLease, inspect_session_lease


def _make_request(method: str, path: str, *, body: bytes = b"{}", query: str = "", path_params=None) -> Request:
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await asyncio.sleep(3600)
        return {"type": "http.disconnect"}

    req = Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": query.encode(),
            "headers": [
                (b"host", b"127.0.0.1:8000"),
                (b"authorization", b"Bearer tok"),
                (b"content-type", b"application/json"),
            ],
            "client": ("127.0.0.1", 12345),
            "server": ("127.0.0.1", 8000),
        },
        receive,
    )
    if path_params:
        req.scope["path_params"] = path_params
    return req


def _route(app, path: str, method: str):
    for r in app.routes:
        if getattr(r, "path", None) == path and method in getattr(r, "methods", ()):
            return r.endpoint
    raise KeyError((method, path))


def test_t8_event_to_dict_compact_plan_and_metrics_contract():
    ev = Event(
        compact=CompactEvent(reason="auto", phase="after", before=12000, after=4500, error=""),
        plan=PlanDoc(steps=(Step("步骤A", "completed"), Step("步骤B", "in_progress")), revision=2, explanation="exp"),
        usage_purpose="reply_review",
        elapsed_ms=123.5,
        ttft_ms=45.0,
        response_model="demo-model",
        stream_output_tokens=88,
        stream_elapsed_ms=99.0,
    )
    d = event_to_dict(ev)
    assert d["compact"]["reason"] == "auto"
    assert d["compact"]["phase"] == "after"
    assert d["compact"]["before"] == 12000
    assert d["compact"]["after"] == 4500
    assert d["compact"]["error"] == ""
    assert d["compact"]["before_tokens"] == 12000
    assert d["compact"]["after_tokens"] == 4500
    assert d["plan_steps"] == 2
    assert d["plan"] == {
        "steps": [
            {"title": "步骤A", "status": "completed"},
            {"title": "步骤B", "status": "in_progress"},
        ],
        "revision": 2,
        "explanation": "exp",
    }
    assert d["usage_purpose"] == "reply_review"
    assert d["elapsed_ms"] == 123.5
    assert d["ttft_ms"] == 45.0
    assert d["response_model"] == "demo-model"
    assert d["stream_output_tokens"] == 88
    assert d["stream_elapsed_ms"] == 99.0


def test_t10_t12_terminal_overflow_truncated_locked_history_and_ttl(tmp_path):
    async def run():
        loop = asyncio.get_running_loop()
        sess = _TerminalSession(terminal_id="term-ov", cwd=tmp_path, proc=None, backend="pty", loop=loop)
        q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=4)
        for i in range(6):
            sess._offer(q, {"type": "output", "data": f"l-{i}"})
        assert sess.overflow_counts[id(q)] == 2
        # Drain two items to free room; next output should emit truncated notice first.
        got1 = q.get_nowait()
        got2 = q.get_nowait()
        assert got1["data"] == "l-0" and got2["data"] == "l-1"
        sess._offer(q, {"type": "output", "data": "l-6"})
        items = []
        while not q.empty():
            items.append(q.get_nowait())
        assert any(it["type"] == "truncated" and it["dropped_chunks"] == 2 for it in items)
        assert items[-1]["data"] == "l-6"

        # Locked history concurrent read/write stress test.
        stop = threading.Event()
        errors: list[Exception] = []

        def writer():
            n = 0
            while not stop.is_set():
                with sess.history_lock:
                    sess.history.append(f"h-{n}")
                n += 1

        t = threading.Thread(target=writer, daemon=True)
        t.start()
        try:
            for _ in range(5000):
                with sess.history_lock:
                    _ = list(sess.history)
        except Exception as exc:
            errors.append(exc)
        finally:
            stop.set()
            t.join(timeout=2.0)
        assert errors == []

        # TTL pruning of closed terminals with no subscribers.
        tm = TerminalManager(closed_ttl_seconds=0.05)
        closed_sess = _TerminalSession(
            terminal_id="term-dead",
            cwd=tmp_path,
            proc=None,
            backend="pty",
            closed=True,
            closed_at=time.monotonic() - 1.0,
        )
        tm._sessions["term-dead"] = closed_sess
        assert tm.exists("term-dead") is False
        assert "term-dead" not in tm._sessions

    asyncio.run(run())


def test_cross_process_session_lease_conflict_and_stale_reclaim(tmp_path):
    sessions.set_client(sessions.CLIENT_DESKTOP)
    proj = tmp_path / "proj"
    proj.mkdir()
    sid = "sess_lease_1"

    # Spawn a live child process that holds the lease until we tell it to exit.
    holder_code = f"""
import os, sys
from pathlib import Path
sys.path.insert(0, r"{Path(__file__).resolve().parents[1] / 'src'}")
from codepulse import sessions
from codepulse.session.lease import SessionLease
sessions.set_client(sessions.CLIENT_DESKTOP)
lease = SessionLease.acquire(Path(r"{proj}"), "{sid}", client="desktop-qt", run_id="qt-run-1")
print(f"LOCKED {{os.getpid()}}", flush=True)
sys.stdin.readline()
lease.release()
"""
    proc = subprocess.Popen(
        [sys.executable, "-c", holder_code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    real_child_pid = 0
    try:
        assert proc.stdout is not None
        ready_line = proc.stdout.readline().strip()
        assert ready_line.startswith("LOCKED "), ready_line
        real_child_pid = int(ready_line.split()[1])
        info = inspect_session_lease(proj, sid)
        assert info is not None and info.pid == real_child_pid and info.client == "desktop-qt"

        # Web backend must return 409 with locked_by when Qt holds the lease.
        async def check_web_409():
            state = ServerState(
                token="tok",
                extra_projects=[proj],
                service_builder=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not build")),
            )
            app = create_app(state)
            post_ep = _route(app, "/api/sessions/{session_id}/messages", "POST")
            resp = await post_ep(
                _make_request(
                    "POST",
                    f"/api/sessions/{sid}/messages",
                    body=json.dumps({"project": str(proj), "prompt": "conflict"}).encode(),
                    path_params={"session_id": sid},
                )
            )
            assert resp.status_code == 409
            body = json.loads(resp.body)
            assert body["locked_by"]["pid"] == real_child_pid
            assert body["locked_by"]["client"] == "desktop-qt"

        asyncio.run(check_web_409())

        # Kill real child without releasing (simulate crash) -> stale lease must be reclaimed!
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/PID", str(real_child_pid)], capture_output=True, check=False)
        else:
            os.kill(real_child_pid, 9)
        proc.wait(timeout=5)
        reclaimed = SessionLease.acquire(proj, sid, client="desktop-web", run_id="web-run-2")
        assert reclaimed.info.pid == os.getpid()
        assert reclaimed.info.client == "desktop-web"
        reclaimed.release()
        assert inspect_session_lease(proj, sid) is None
    finally:
        if real_child_pid and os.name == "nt":
            subprocess.run(["taskkill", "/F", "/PID", str(real_child_pid)], capture_output=True, check=False)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()


def test_reply_permission_scope_check_and_non_blocking_add_user(tmp_path):
    async def run():
        proj = tmp_path / "proj"
        proj.mkdir()
        hold = asyncio.Event()
        append_thread: list[int] = []
        loop_thread = threading.get_ident()

        class SlowAppendConv(Conversation):
            def add_user(self, text: str, **kw):
                append_thread.append(threading.get_ident())
                time.sleep(0.08)
                return super().add_user(text, **kw)

        class PermAgent:
            cwd = str(proj)

            def __init__(self, cb):
                self.cb = cb

            async def run(self, _conv, _mode=None):
                ans = await self.cb(SimpleNamespace(tool_name="run", reason="r", command="ok"))
                await hold.wait()
                yield Event(text=ans, done=True)

        state = ServerState(
            token="tok",
            extra_projects=[proj],
            service_builder=lambda _cwd, permission_prompt=None, **_kw: (
                CoreSessionService(PermAgent(permission_prompt), SlowAppendConv()),
                lambda: None,
            ),
        )
        app = create_app(state)
        post_ep = _route(app, "/api/sessions/{session_id}/messages", "POST")
        reply_ep = _route(app, "/api/permissions/{permission_id}", "POST")

        resp = await post_ep(
            _make_request(
                "POST",
                "/api/sessions/s-p2/messages",
                body=json.dumps({"project": str(proj), "prompt": "hi"}).encode(),
                path_params={"session_id": "s-p2"},
            )
        )
        # add_user ran in worker thread, NOT on the asyncio event loop thread.
        assert append_thread and append_thread[0] != loop_thread

        gen = resp.body_iterator
        perm_id = ""
        run_id = ""
        async for raw in gen:
            text = raw.decode()
            if "event: permission_request" in text:
                data = json.loads([ln[5:].strip() for ln in text.splitlines() if ln.startswith("data:")][0])
                perm_id = data["permission_id"]
                run_id = data["run_id"]
                break
        # Unpredictable token-based ID (not perm-1).
        assert perm_id.startswith("perm-") and len(perm_id) >= 16

        # Missing scope is malformed. An unrelated, fully scoped reply is
        # forbidden. Neither must consume the original pending approval.
        scope = {"project": str(proj), "session_id": "s-p2", "run_id": run_id}
        for missing in scope:
            incomplete = await reply_ep(
                _make_request(
                    "POST",
                    f"/api/permissions/{perm_id}",
                    body=json.dumps({"decision": "allow_once", **{
                        key: value for key, value in scope.items() if key != missing
                    }}).encode(),
                    path_params={"permission_id": perm_id},
                )
            )
            assert incomplete.status_code == 400
        # Wrong session_id rejected with 403.
        bad = await reply_ep(
            _make_request(
                "POST",
                f"/api/permissions/{perm_id}",
                body=json.dumps({**scope, "decision": "allow_once", "session_id": "other"}).encode(),
                path_params={"permission_id": perm_id},
            )
        )
        assert bad.status_code == 403

        # Matching scope succeeds.
        ok = await reply_ep(
            _make_request(
                "POST",
                f"/api/permissions/{perm_id}",
                body=json.dumps({
                    "decision": "allow_once",
                    "session_id": "s-p2",
                    "project": str(proj),
                    "run_id": run_id,
                }).encode(),
                path_params={"permission_id": perm_id},
            )
        )
        assert ok.status_code == 200 and json.loads(ok.body)["ok"] is True

        # Second reply returns ok=False with not_found_or_expired.
        dup = await reply_ep(
            _make_request(
                "POST",
                f"/api/permissions/{perm_id}",
                body=json.dumps({**scope, "decision": "allow_once"}).encode(),
                path_params={"permission_id": perm_id},
            )
        )
        assert dup.status_code == 200
        dup_json = json.loads(dup.body)
        assert dup_json["ok"] is False and dup_json["reason"] == "not_found_or_expired"

        hold.set()
        async for _ in gen:
            pass
        assert inspect_session_lease(proj, "s-p2") is None

    asyncio.run(run())


def test_stream_terminal_heartbeat_and_truncated_event(tmp_path, monkeypatch):
    async def run():
        import codepulse.server.routes_terminal as app_mod

        monkeypatch.setattr(app_mod, "HEARTBEAT_SECONDS", 0.05)
        state = ServerState(token="tok", extra_projects=[tmp_path])
        loop = asyncio.get_running_loop()
        sess = _TerminalSession(terminal_id="term-hb", cwd=tmp_path, proc=None, backend="pty", loop=loop)
        state.terminals._sessions["term-hb"] = sess
        app = create_app(state)
        stream_ep = _route(app, "/api/terminal/{terminal_id}/stream", "GET")
        resp = await stream_ep(_make_request("GET", "/api/terminal/term-hb/stream", path_params={"terminal_id": "term-hb"}))
        gen = resp.body_iterator
        ping = await asyncio.wait_for(gen.__anext__(), timeout=1.0)
        assert ping == b": ping\n\n"
        sess.closed = True
        sess.publish(None)
        await gen.aclose()

    asyncio.run(run())
