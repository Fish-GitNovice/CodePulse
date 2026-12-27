"""Isolated automated tests for server/turn_hub.py and Phase 1 server/app.py integration."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

import pytest
from starlette.requests import Request

from codepulse import sessions
from codepulse.agent.headless_runtime import CoreSessionService
from codepulse.agent.types import Event
from codepulse.conversation import Conversation
from codepulse.server.app import ServerState, create_app
from codepulse.server.turn_hub import TurnEventHub, make_turn_key


def _make_request(
    method: str,
    path: str,
    *,
    body: bytes = b"{}",
    query: str = "",
    token: str = "tok",
    extra_headers: list[tuple[bytes, bytes]] | None = None,
    path_params: dict[str, str] | None = None,
) -> Request:
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await asyncio.sleep(3600)
        return {"type": "http.disconnect"}

    headers = [
        (b"host", b"127.0.0.1:8000"),
        (b"authorization", f"Bearer {token}".encode()),
        (b"content-type", b"application/json"),
    ]
    if extra_headers:
        headers.extend(extra_headers)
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
            "headers": headers,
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


def _parse_sse(raw: bytes) -> tuple[int | None, str, dict[str, Any] | None]:
    text = raw.decode("utf-8")
    if text.startswith(":") or text.startswith("retry:"):
        return None, text.strip(), None
    ev_id: int | None = None
    ev_name = "message"
    data_str = ""
    for line in text.splitlines():
        if line.startswith("id:"):
            ev_id = int(line[3:].strip())
        elif line.startswith("event:"):
            ev_name = line[6:].strip()
        elif line.startswith("data:"):
            data_str += line[5:].strip()
    return ev_id, ev_name, json.loads(data_str) if data_str else None


def test_t1_routes_and_sse_id_retry_framing(tmp_path):
    async def run():
        proj = tmp_path / "p"
        proj.mkdir()

        class OneShot:
            cwd = str(proj)

            async def run(self, _conv, _mode=None):
                yield Event(text="hello")
                yield Event(done=True)

        state = ServerState(
            token="tok",
            extra_projects=[proj],
            service_builder=lambda _cwd, **kw: (
                CoreSessionService(OneShot(), kw.get("conversation") or Conversation()),
                lambda: None,
            ),
        )
        app = create_app(state)
        routes = {(r.path, tuple(sorted(r.methods))) for r in app.routes if "session" in r.path}
        assert any(p == "/api/sessions/{session_id}/events" and "GET" in ms for p, ms in routes)

        post_ep = _route(app, "/api/sessions/{session_id}/messages", "POST")
        req = _make_request(
            "POST",
            "/api/sessions/s1/messages",
            body=json.dumps({"project": str(proj), "prompt": "hi"}).encode(),
            path_params={"session_id": "s1"},
        )
        resp = await post_ep(req)
        frames = [_parse_sse(chunk) async for chunk in resp.body_iterator]
        assert frames[0][1].startswith("retry:")
        event_frames = [f for f in frames if f[2] is not None]
        ids = [f[0] for f in event_frames]
        assert ids == list(range(1, len(event_frames) + 1))
        assert [f[1] for f in event_frames] == ["ready", "agent", "agent", "done"]
        assert all(f[2]["run_id"] for f in event_frames)

    asyncio.run(run())


def test_t2_disconnect_does_not_cancel_turn_and_multi_subscriber_reconnect(tmp_path):
    async def run():
        proj = tmp_path / "p"
        proj.mkdir()
        actions: list[str] = []
        perm_result: list[str] = []
        release_second = asyncio.Event()

        class PermAgent:
            cwd = str(proj)

            def __init__(self, cb):
                self.cb = cb

            async def run(self, _conv, _mode=None):
                yield Event(text="before")
                ans = await self.cb(SimpleNamespace(tool_name="run", reason="check", command="echo ok"))
                perm_result.append(ans)
                await release_second.wait()
                yield Event(text=f"after:{ans}", done=True)

        def builder(_cwd, *, permission_prompt=None, **kw):
            svc = CoreSessionService(PermAgent(permission_prompt), kw.get("conversation") or Conversation())
            orig_cancel = svc.cancel

            def tracked():
                actions.append("cancel")
                return orig_cancel()

            svc.cancel = tracked  # type: ignore[method-assign]
            return svc, (lambda: actions.append("cleanup"))

        state = ServerState(token="tok", extra_projects=[proj], service_builder=builder)
        app = create_app(state)
        post_ep = _route(app, "/api/sessions/{session_id}/messages", "POST")
        events_ep = _route(app, "/api/sessions/{session_id}/events", "GET")
        get_ep = _route(app, "/api/sessions/{session_id}", "GET")
        reply_ep = _route(app, "/api/permissions/{permission_id}", "POST")

        req = _make_request(
            "POST",
            "/api/sessions/s2/messages",
            body=json.dumps({"project": str(proj), "prompt": "go"}).encode(),
            path_params={"session_id": "s2"},
        )
        resp = await post_ep(req)
        gen = resp.body_iterator
        seen_seq = 0
        run_id = ""
        perm_id = ""
        async for chunk in gen:
            ev_id, ev_name, payload = _parse_sse(chunk)
            if payload is not None:
                seen_seq = ev_id or seen_seq
                run_id = payload["run_id"]
                if ev_name == "permission_request":
                    perm_id = payload["permission_id"]
                    break
        # Simulate first subscriber dropping abruptly.
        t = asyncio.create_task(gen.__anext__())
        await asyncio.sleep(0.02)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        await gen.aclose()
        await asyncio.sleep(0.05)

        assert actions == []  # Backend turn NOT killed by disconnect.
        assert state.hub.get(make_turn_key(proj, "s2")) is not None

        # Check snapshot API exposes running + pending permission for reload.
        # Persist one message first so load_session finds the file.
        from codepulse.llm import Message
        w = sessions.Writer(str(proj), "s2")
        w.append(Message(role="user", content="go"))
        w.close()
        snap_resp = await get_ep(
            _make_request("GET", "/api/sessions/s2", query=f"project={quote(str(proj))}", path_params={"session_id": "s2"})
        )
        snap = json.loads(snap_resp.body)
        assert snap["running"] is True
        assert snap["active_run_id"] == run_id
        assert len(snap["pending_permissions"]) == 1
        assert snap["pending_permissions"][0]["permission_id"] == perm_id

        # Attach TWO concurrent subscribers; closing one leaves the other intact.
        ev_resp_a = await events_ep(
            _make_request(
                "GET",
                "/api/sessions/s2/events",
                query=f"project={quote(str(proj))}&run_id={run_id}",
                extra_headers=[(b"last-event-id", str(seen_seq - 1).encode())],
                path_params={"session_id": "s2"},
            )
        )
        ev_resp_b = await events_ep(
            _make_request(
                "GET",
                "/api/sessions/s2/events",
                query=f"project={quote(str(proj))}&run_id={run_id}&after={seen_seq}",
                path_params={"session_id": "s2"},
            )
        )
        gen_a = ev_resp_a.body_iterator
        gen_b = ev_resp_b.body_iterator

        # Subscriber A replays permission_request via Last-Event-ID, then closes.
        _ = await gen_a.__anext__()  # retry:
        replayed_id, replayed_name, replayed_payload = _parse_sse(await gen_a.__anext__())
        assert replayed_name == "permission_request" and replayed_id == seen_seq
        assert replayed_payload is not None and replayed_payload["permission_id"] == perm_id
        await gen_a.aclose()
        assert actions == []

        # Approve via reply_permission with matching scope, then verify Subscriber B finishes cleanly.
        rep = await reply_ep(
            _make_request(
                "POST",
                f"/api/permissions/{perm_id}",
                body=json.dumps({
                    "decision": "allow_once",
                    "session_id": "s2",
                    "project": str(proj),
                    "run_id": run_id,
                }).encode(),
                path_params={"permission_id": perm_id},
            )
        )
        assert rep.status_code == 200 and json.loads(rep.body)["ok"] is True
        release_second.set()

        b_events = [_parse_sse(c) async for c in gen_b]
        b_names = [f[1] for f in b_events if f[2] is not None]
        assert "done" in b_names
        assert perm_result == ["allow_once"]
        assert "cancel" not in actions
        assert actions == ["cleanup"]

    asyncio.run(run())


def test_t3_t14_disconnect_during_builder_and_load_unlocks_and_cleans_up(tmp_path, monkeypatch):
    async def run():
        proj = tmp_path / "p"
        proj.mkdir()
        entered_build = threading.Event()
        cleanup_done = asyncio.Event()
        cleanup_calls: list[str] = []

        def slow_builder(_cwd, **kw):
            entered_build.set()
            time.sleep(0.15)

            class Dummy:
                cwd = str(proj)

                async def run(self, _c, _m=None):
                    yield Event(done=True)

            async def cleanup():
                cleanup_calls.append("cleanup")
                cleanup_done.set()

            return CoreSessionService(Dummy(), kw.get("conversation") or Conversation()), cleanup

        state = ServerState(token="tok", extra_projects=[proj], service_builder=slow_builder)
        app = create_app(state)
        post_ep = _route(app, "/api/sessions/{session_id}/messages", "POST")

        task = asyncio.create_task(
            post_ep(
                _make_request(
                    "POST",
                    "/api/sessions/s3/messages",
                    body=json.dumps({"project": str(proj), "prompt": "hi"}).encode(),
                    path_params={"session_id": "s3"},
                )
            )
        )
        while not entered_build.is_set():
            await asyncio.sleep(0.005)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # Placeholder is released immediately (not permanently bricked with 409).
        assert state.hub.get(make_turn_key(proj, "s3")) is None
        await asyncio.wait_for(cleanup_done.wait(), timeout=2.0)
        assert cleanup_calls == ["cleanup"]

        # Contrast: POST /cancel during service_builder still returns 409 回合已取消.
        entered_build.clear()
        cleanup_done.clear()
        cleanup_calls.clear()
        task_c = asyncio.create_task(
            post_ep(
                _make_request(
                    "POST",
                    "/api/sessions/s3b/messages",
                    body=json.dumps({"project": str(proj), "prompt": "hi"}).encode(),
                    path_params={"session_id": "s3b"},
                )
            )
        )
        while not entered_build.is_set():
            await asyncio.sleep(0.005)
        cancel_ep = _route(app, "/api/sessions/{session_id}/cancel", "POST")
        cresp = await cancel_ep(
            _make_request(
                "POST",
                "/api/sessions/s3b/cancel",
                query=f"project={quote(str(proj))}",
                path_params={"session_id": "s3b"},
            )
        )
        assert json.loads(cresp.body)["cancelled"] is True
        resp_c = await task_c
        assert resp_c.status_code == 409
        assert cleanup_calls == ["cleanup"]
        assert state.hub.get(make_turn_key(proj, "s3b")) is None

        # Disconnect during sessions.load_session releases placeholder cleanly.
        orig_load = sessions.load_session
        entered_load = threading.Event()

        def slow_load(_p, sid):
            entered_load.set()
            time.sleep(0.12)
            raise FileNotFoundError(sid)

        monkeypatch.setattr(sessions, "load_session", slow_load)
        try:
            task_ld = asyncio.create_task(
                post_ep(
                    _make_request(
                        "POST",
                        "/api/sessions/s3ld/messages",
                        body=json.dumps({"project": str(proj), "prompt": "hi"}).encode(),
                        path_params={"session_id": "s3ld"},
                    )
                )
            )
            while not entered_load.is_set():
                await asyncio.sleep(0.005)
            task_ld.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task_ld
            await asyncio.sleep(0.15)
            assert state.hub.get(make_turn_key(proj, "s3ld")) is None
        finally:
            monkeypatch.setattr(sessions, "load_session", orig_load)

    asyncio.run(run())


def test_t4_slow_subscriber_evicted_without_blocking_runner_and_aclosing_order(tmp_path):
    async def run():
        proj = tmp_path / "p"
        proj.mkdir()
        timeline: list[tuple[str, float]] = []
        t0 = time.perf_counter()

        def mark(label: str) -> None:
            timeline.append((label, round((time.perf_counter() - t0) * 1000, 2)))

        class FloodAgent:
            cwd = str(proj)

            async def run(self, _conv, _mode=None):
                try:
                    for i in range(60):
                        yield Event(tool=None, notice=f"n-{i}")
                    await asyncio.sleep(0.1)
                    yield Event(text="end", done=True)
                except asyncio.CancelledError:
                    mark("agent_cancelled")
                    raise
                finally:
                    mark("agent_finally_start")
                    await asyncio.sleep(0.05)
                    mark("agent_finally_end")

        async def cleanup():
            mark("cleanup_start")

        state = ServerState(
            token="tok",
            extra_projects=[proj],
            service_builder=lambda _cwd, **kw: (
                CoreSessionService(FloodAgent(), kw.get("conversation") or Conversation()),
                cleanup,
            ),
        )
        # Tight subscriber cap to trigger eviction deterministically.
        state.hub = TurnEventHub(subscriber_max_events=8, ring_max_events=100, heartbeat_seconds=0.05)
        state._active_turns = state.hub._turns
        app = create_app(state)
        post_ep = _route(app, "/api/sessions/{session_id}/messages", "POST")

        resp = await post_ep(
            _make_request(
                "POST",
                "/api/sessions/s4/messages",
                body=json.dumps({"project": str(proj), "prompt": "flood"}).encode(),
                path_params={"session_id": "s4"},
            )
        )
        # Do NOT consume fast enough; wait for runner to complete without blocking.
        await asyncio.sleep(0.25)
        assert state.hub.get(make_turn_key(proj, "s4")) is None  # Runner finished cleanly!

        # Evicted slow subscriber receives resync_required (reason=slow_consumer).
        evicted_frames = [_parse_sse(c) async for c in resp.body_iterator]
        assert any(
            name == "resync_required" and payload and payload.get("reason") == "slow_consumer"
            for _id, name, payload in evicted_frames
        )

        # Verify aclosing order: agent_finally_end happens strictly BEFORE cleanup_start.
        order = {label: idx for idx, (label, _ms) in enumerate(timeline)}
        assert order["agent_finally_end"] < order["cleanup_start"], timeline

    asyncio.run(run())


def test_t5_heartbeat_t6_permission_cancel_vs_expire_and_tombstone_replay(tmp_path):
    async def run():
        proj = tmp_path / "p"
        proj.mkdir()
        perm_entered = asyncio.Event()
        after_perm_ran: list[str] = []

        class PermAgent:
            cwd = str(proj)

            def __init__(self, cb):
                self.cb = cb

            async def run(self, _conv, _mode=None):
                perm_entered.set()
                ans = await self.cb(SimpleNamespace(tool_name="run", reason="r", command="ls"))
                after_perm_ran.append(ans)
                yield Event(done=True)

        state = ServerState(
            token="tok",
            extra_projects=[proj],
            service_builder=lambda _cwd, permission_prompt=None, **kw: (
                CoreSessionService(PermAgent(permission_prompt), kw.get("conversation") or Conversation()),
                lambda: None,
            ),
        )
        state.hub.heartbeat_seconds = 0.05
        app = create_app(state)
        post_ep = _route(app, "/api/sessions/{session_id}/messages", "POST")
        cancel_ep = _route(app, "/api/sessions/{session_id}/cancel", "POST")
        events_ep = _route(app, "/api/sessions/{session_id}/events", "GET")

        resp = await post_ep(
            _make_request(
                "POST",
                "/api/sessions/s5/messages",
                body=json.dumps({"project": str(proj), "prompt": "p"}).encode(),
                path_params={"session_id": "s5"},
            )
        )
        gen = resp.body_iterator
        got_ping = False
        perm_id = ""
        run_id = ""
        last_seq = 0
        async for chunk in gen:
            ev_id, ev_name, payload = _parse_sse(chunk)
            if ev_name == ": ping":
                got_ping = True
                break
            if payload is not None:
                last_seq = ev_id or last_seq
                run_id = payload["run_id"]
                if ev_name == "permission_request":
                    perm_id = payload["permission_id"]
                    # Keep waiting for at least one heartbeat ping.
        assert got_ping is True
        assert perm_id

        # Cancel turn: must emit permission_expired with REAL perm_id and reason="cancelled",
        # and _permission_prompt must NOT swallow CancelledError.
        await cancel_ep(
            _make_request(
                "POST",
                "/api/sessions/s5/cancel",
                query=f"project={quote(str(proj))}",
                path_params={"session_id": "s5"},
            )
        )
        tail = [_parse_sse(c) async for c in gen]
        expired = [
            payload for _id, name, payload in tail if name == "permission_expired" and payload is not None
        ]
        assert len(expired) == 1
        assert expired[0]["permission_id"] == perm_id
        assert expired[0]["reason"] == "cancelled"
        assert after_perm_ran == []  # CancelledError propagated, never returned "deny".

        # Reconnect right after turn ended -> tombstone replays missing frames cleanly.
        tomb_resp = await events_ep(
            _make_request(
                "GET",
                "/api/sessions/s5/events",
                query=f"project={quote(str(proj))}&run_id={run_id}&after={last_seq}",
                path_params={"session_id": "s5"},
            )
        )
        tomb_frames = [_parse_sse(c) async for c in tomb_resp.body_iterator]
        tomb_names = [n for _i, n, p in tomb_frames if p is not None]
        assert "permission_expired" in tomb_names and "done" in tomb_names

        # Cursor evicted / unknown session -> resync_required.
        miss_resp = await events_ep(
            _make_request(
                "GET",
                "/api/sessions/never-ran/events",
                query=f"project={quote(str(proj))}",
                path_params={"session_id": "never-ran"},
            )
        )
        miss_frames = [_parse_sse(c) async for c in miss_resp.body_iterator]
        assert any(n == "resync_required" and p and p["reason"] == "no_active_turn" for _i, n, p in miss_frames)

    asyncio.run(run())


def test_t6b_direct_timeout_emits_expired_reason_and_t7_cross_project_isolation(tmp_path):
    async def run():
        proj_a = tmp_path / "pa"
        proj_b = tmp_path / "pb"
        proj_a.mkdir()
        proj_b.mkdir()
        hold = asyncio.Event()

        class HoldAgent:
            cwd = str(proj_a)

            async def run(self, _conv, _mode=None):
                await hold.wait()
                yield Event(done=True)

        state = ServerState(
            token="tok",
            extra_projects=[proj_a, proj_b],
            service_builder=lambda _cwd, **kw: (
                CoreSessionService(HoldAgent(), kw.get("conversation") or Conversation()),
                lambda: None,
            ),
        )
        app = create_app(state)
        post_ep = _route(app, "/api/sessions/{session_id}/messages", "POST")
        del_ep = _route(app, "/api/sessions/{session_id}", "DELETE")
        cancel_ep = _route(app, "/api/sessions/{session_id}/cancel", "POST")

        ra = await post_ep(
            _make_request(
                "POST",
                "/api/sessions/same/messages",
                body=json.dumps({"project": str(proj_a), "prompt": "a"}).encode(),
                path_params={"session_id": "same"},
            )
        )
        # Same session_id in proj_a returns 409 (single-process mutex preserved).
        ra_dup = await post_ep(
            _make_request(
                "POST",
                "/api/sessions/same/messages",
                body=json.dumps({"project": str(proj_a), "prompt": "a2"}).encode(),
                path_params={"session_id": "same"},
            )
        )
        assert ra_dup.status_code == 409

        # Same session_id in proj_b is completely isolated!
        rb = await post_ep(
            _make_request(
                "POST",
                "/api/sessions/same/messages",
                body=json.dumps({"project": str(proj_b), "prompt": "b"}).encode(),
                path_params={"session_id": "same"},
            )
        )
        assert rb.status_code == 200

        # Cancel without project is rejected (400) instead of targeting another project.
        amb = await cancel_ep(
            _make_request("POST", "/api/sessions/same/cancel", path_params={"session_id": "same"})
        )
        assert amb.status_code == 400

        # Explicit project delete on proj_c (not running) would succeed; on proj_b returns 409.
        db = await del_ep(
            _make_request(
                "DELETE",
                "/api/sessions/same",
                query=f"project={quote(str(proj_b))}",
                path_params={"session_id": "same"},
            )
        )
        assert db.status_code == 409

        # Test direct permission TTL cancellation emits reason="expired" (not "cancelled").
        turn_a = state.hub.get(make_turn_key(proj_a, "same"))
        assert turn_a is not None
        pid, fut = state.register_turn_permission(turn_a, SimpleNamespace(tool_name="run", reason="ttl"))
        assert fut.done() is False
        assert state.expire_turn_permission(turn_a, pid, reason="expired") is True
        assert any(
            f.event == "permission_expired" and f.payload["permission_id"] == pid and f.payload["reason"] == "expired"
            for f in turn_a.ring
        )

        # Clean up both turns.
        hold.set()
        async for _ in ra.body_iterator:
            pass
        async for _ in rb.body_iterator:
            pass

    asyncio.run(run())


def test_hub_cursor_eviction_and_run_mismatch():
    async def run():
        hub = TurnEventHub(ring_max_events=5, tombstone_tail_events=3, tombstone_ttl_seconds=10.0)
        key = make_turn_key(Path(".").resolve(), "s-ev")
        rec = hub.reserve(key)
        assert rec is not None
        for i in range(10):
            hub.publish(rec, "agent", {"text": f"t-{i}"})
        _r, _s, _rep, ctrl = hub.resolve_attach(key, run_id=rec.run_id, after=1)
        assert ctrl is not None and ctrl.event == "resync_required" and ctrl.payload["reason"] == "cursor_evicted"
        _r2, _s2, _rep2, ctrl2 = hub.resolve_attach(key, run_id="wrong-run", after=8)
        assert ctrl2 is not None and ctrl2.event == "resync_required" and ctrl2.payload["reason"] == "run_mismatch"
        _r3, _s3, _rep3, ctrl3 = hub.resolve_attach(key, run_id=rec.run_id, after=999)
        assert ctrl3 is not None and ctrl3.event == "resync_required" and ctrl3.payload["reason"] == "cursor_ahead"

    asyncio.run(run())


def test_get_session_returns_live_snapshot_before_first_disk_flush(tmp_path):
    async def run():
        proj = tmp_path / "p"
        proj.mkdir()
        release = asyncio.Event()
        entered = asyncio.Event()

        class WaitingAgent:
            cwd = str(proj)

            def __init__(self, perm_prompt):
                self._perm_prompt = perm_prompt

            async def run(self, _conv, _mode=None):
                entered.set()
                await self._perm_prompt(SimpleNamespace(tool_name="run", reason="need ok", command="echo 1"))
                await release.wait()
                yield Event(text="done", done=True)

        state = ServerState(
            token="tok",
            extra_projects=[proj],
            service_builder=lambda _cwd, **kw: (
                CoreSessionService(WaitingAgent(kw["permission_prompt"]), kw.get("conversation") or Conversation()),
                lambda: None,
            ),
        )
        app = create_app(state)
        post_ep = _route(app, "/api/sessions/{session_id}/messages", "POST")
        get_ep = _route(app, "/api/sessions/{session_id}", "GET")

        resp = await post_ep(
            _make_request(
                "POST",
                "/api/sessions/fresh1/messages",
                body=json.dumps({"project": str(proj), "prompt": "first"}).encode(),
                path_params={"session_id": "fresh1"},
            )
        )
        await entered.wait()
        await asyncio.sleep(0.05)

        # No session file exists on disk yet, yet GET must return live running snapshot + pending approval.
        snap = await get_ep(
            _make_request(
                "GET",
                "/api/sessions/fresh1",
                query=f"project={quote(str(proj))}",
                path_params={"session_id": "fresh1"},
            )
        )
        assert snap.status_code == 200
        body = json.loads(snap.body)
        assert body["running"] is True
        assert body["active_run_id"]
        assert len(body["pending_permissions"]) == 1
        assert body["messages"] and body["messages"][0]["role"] == "user"

        pid = body["pending_permissions"][0]["permission_id"]
        assert state.resolve_permission(pid, "allow_once", session_id="fresh1", project=proj) is True
        release.set()
        async for _ in resp.body_iterator:
            pass

    asyncio.run(run())
