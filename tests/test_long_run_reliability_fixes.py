"""Regression tests for long-run reliability report fixes (I-1..I-5)."""
from __future__ import annotations

import asyncio
import gc
import json
import os
from types import SimpleNamespace
import weakref

import pytest
from starlette.testclient import TestClient
import yaml

from codepulse.agent import Agent, Event, RetryStatus
from codepulse.agent.headless_runtime import event_to_dict
from codepulse.agent.types import STREAM_MAX_RETRIES
from codepulse.conversation import Conversation
from codepulse.hook.engine import Engine as HookEngine
from codepulse.llm import StreamEnd, TextDelta
from codepulse.llm.errors import NetworkError
from codepulse.metrics import TurnMetrics
from codepulse.server import ServerState, create_app
from codepulse.session.backends import ProjectBackend
from codepulse.session.controller import SessionController
from codepulse.session.runtime_pool import ProjectRuntimePool, SessionBuildSpec, build_session_service
from codepulse.skills import ActiveSkills, Catalog
from codepulse.tool import LoadSkillTool, new_default_registry


class _ScriptedProvider:
    name = "scripted"
    model = "scripted-model"
    context_window = 100_000
    reasoning_label = ""
    capabilities = frozenset()

    def __init__(self, scripts):
        self._scripts = list(scripts)
        self.calls = 0

    async def stream(self, _request):
        idx = self.calls
        self.calls += 1
        for item in self._scripts[idx]:
            if isinstance(item, Exception):
                raise item
            yield item


def test_i1_session_controller_detach_does_not_clobber_rebound_controller(tmp_path):
    conv = Conversation()
    conv.add_user("hello")

    gc.collect()
    gc.disable()
    try:
        ctrl1 = SessionController(tmp_path)
        ctrl1.bind(tmp_path, conv)
        ref1 = weakref.ref(ctrl1)
        ctrl1.close(close_journals=True)
        assert conv.on_append is None
        assert conv.on_replace is None
        assert conv.on_patch is None
        del ctrl1
        assert ref1() is None

        # If a second controller takes over the same Conversation before ctrl_old closes,
        # ctrl_old.close(close_journals=True) must preserve ctrl2's callbacks.
        ctrl_old = SessionController(tmp_path)
        ctrl_old.bind(tmp_path, conv)
        ctrl_new = SessionController(tmp_path)
        ctrl_new.bind(tmp_path, conv)
        assert conv.on_append == ctrl_new.append
        ctrl_old.close(close_journals=True)
        assert conv.on_append == ctrl_new.append
        ctrl_new.close(close_journals=True)
        assert conv.on_append is None
    finally:
        gc.enable()
        gc.collect()


def test_i1_project_backend_and_load_skill_and_agent_release_without_gc(tmp_path):
    gc.collect()
    gc.disable()
    try:
        backend = ProjectBackend(tmp_path)
        backend_refs = {
            "backend": weakref.ref(backend),
            "tasks": weakref.ref(backend.tasks),
            "teams": weakref.ref(backend.teams),
            "runtime": weakref.ref(backend.runtime),
            "agent_tool": weakref.ref(backend.agent_tool),
        }
        asyncio.run(backend.close())
        del backend
        assert {k: r() is not None for k, r in backend_refs.items()} == {k: False for k in backend_refs}

        reg = new_default_registry(tmp_path)
        reg_ref = weakref.ref(reg)
        load_tool = LoadSkillTool(Catalog(), ActiveSkills(), reg)
        reg.register(load_tool)
        del load_tool, reg
        assert reg_ref() is None

        hooks = HookEngine()
        agent = Agent(_ScriptedProvider([[TextDelta("ok"), StreamEnd()]]), new_default_registry(tmp_path), "sys", cwd=str(tmp_path), hook_engine=hooks)
        agent_ref = weakref.ref(agent)
        agent.execution_id = "exec-1"
        assert agent.steering._owner() == "exec-1"
        hooks.set_subagent_runner(hooks.executor.subagent_runner)
        del agent
        assert agent_ref() is None
        # Hook proxy remains safe to invoke if called after Agent release.
        res = asyncio.run(hooks.executor.subagent_runner(None, {}, 1.0, False))
        assert res.error
    finally:
        gc.enable()
        gc.collect()


@pytest.mark.parametrize("enable_subagents", [False, True])
def test_i1_build_session_service_releases_graph_without_gc(tmp_path, monkeypatch, enable_subagents):
    cp_home = tmp_path / "home"
    cp_home.mkdir()
    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.setenv("CODEPULSE_HOME", str(cp_home))
    cfg = {
        "providers": [
            {
                "name": "d",
                "protocol": "openai-compat",
                "model": "deepseek-v4.1-flash-1214",
                "base_url": "https://example.invalid/v1",
                "api_key": "sk-test-placeholder-123456",
                "timeout": 5,
                "params": {"reasoning_effort": "low", "extra_body": {"enable_thinking": True}},
            }
        ],
        "default_provider": "d",
    }
    (cp_home / "config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")

    async def exercise():
        pool = ProjectRuntimePool(max_projects=3, idle_ttl_seconds=60.0)
        # Warmup once so module imports and SSL store caches are settled.
        w_svc, w_cleanup = build_session_service(
            SessionBuildSpec(cwd=proj, model="d", enable_subagents=enable_subagents, enable_mcp=False, runtime_pool=pool)
        )
        await w_cleanup()
        del w_svc, w_cleanup

        gc.collect()
        gc.disable()
        try:
            conv = Conversation()
            conv.add_user("hi")
            svc, cleanup = build_session_service(
                SessionBuildSpec(
                    cwd=proj,
                    model="d",
                    conversation=conv,
                    enable_subagents=enable_subagents,
                    enable_mcp=False,
                    runtime_pool=pool,
                )
            )
            svc.controller.ensure_writer(model="deepseek-v4.1-flash-1214", provider="d")
            svc.controller.append(conv.messages()[0])
            refs = {
                "svc": weakref.ref(svc),
                "agent": weakref.ref(svc.agent),
                "ctrl": weakref.ref(svc.controller),
                "prov": weakref.ref(svc.agent.provider),
                "reg": weakref.ref(svc.agent.registry),
            }
            del conv, svc
            await cleanup()
            del cleanup
            alive = {name: (ref() is not None) for name, ref in refs.items()}
            assert alive == {name: False for name in refs}, alive
        finally:
            gc.enable()
            await pool.close_all()
            gc.collect()

    asyncio.run(exercise())


def test_i3_turn_metrics_prunes_per_directory_and_honors_env(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEPULSE_MAX_TURN_METRICS", "3")
    dir_a = tmp_path / "proj_a" / "metrics"
    dir_b = tmp_path / "proj_b" / "metrics"
    for i in range(6):
        ta = TurnMetrics(dir_a, f"turn-a-{i}")
        ta.observe("outcome", {"outcome": "answered", "completion_status": "completed"})
        os.utime(dir_a / ta.filename, (1000 + i, 1000 + i))
    for i in range(5):
        tb = TurnMetrics(dir_b, f"turn-b-{i}")
        tb.observe("outcome", {"outcome": "answered", "completion_status": "completed"})
        os.utime(dir_b / tb.filename, (2000 + i, 2000 + i))
    assert len(list(dir_a.glob("*.json"))) == 3
    assert len(list(dir_b.glob("*.json"))) == 3


def test_i4_retry_status_emits_distinct_phases_and_dedups_tui(tmp_path, monkeypatch):
    from codepulse.tui import stream as tui_stream

    async def no_sleep(_delay):
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    provider = _ScriptedProvider([[NetworkError("offline")], [TextDelta("ok"), StreamEnd()]])
    conv = Conversation()
    conv.add_user("hello")
    agent = Agent(provider, new_default_registry(tmp_path), "sys", cwd=str(tmp_path))

    async def collect():
        return [ev async for ev in agent.run(conv)]

    events = asyncio.run(collect())
    retry_events = [ev for ev in events if ev.retry is not None]
    assert len(retry_events) == 2
    waiting, starting = retry_events[0].retry, retry_events[1].retry
    assert waiting.phase == "scheduled" and waiting.retry_at is not None
    assert starting.phase == "started" and starting.retry_at is None
    assert starting.limit == STREAM_MAX_RETRIES

    assert event_to_dict(retry_events[0])["retry"]["phase"] == "scheduled"
    assert event_to_dict(retry_events[1])["retry"]["phase"] == "started"
    assert "phase" not in event_to_dict(Event(retry=RetryStatus("timeout", 1, 3)))["retry"]

    # TUI stream should NOT print duplicate retry notice for started/interrupted phases.
    notices = []
    calls = []

    class _FakeController:
        async def flush_checkpoints(self):
            pass

        def create_agent(self, *_a, **_kw):
            return SimpleNamespace(pending_clarification=None)

        async def run(self, _agent, mode="normal"):
            yield retry_events[0]
            yield retry_events[1]
            yield Event(retry=RetryStatus("offline", 1, 5, retry_at=None, phase="interrupted"))
            yield Event(done=True, outcome="answered")

    app = SimpleNamespace(
        session_controller=_FakeController(),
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
        total_output_tokens=0,
        turn_output_tokens=0,
        input_tokens=0,
        output_tokens=0,
        cache_read=0,
        cache_write=0,
        show_notice=lambda msg, kind="": notices.append((msg, kind)),
        query_one=lambda *_a, **_kw: SimpleNamespace(
            finish_typing=lambda: None,
            write=lambda *_a, **_kw: None,
            reset_typing=lambda: None,
        ),
        refresh_streaming_view=lambda: None,
        _update_context_meter=lambda: None,
        append_thinking=lambda _t: None,
        append_reply=lambda t: calls.append(("reply", t)),
        commit_reply=lambda: None,
        show_tool=lambda _t: None,
        finish_tool=lambda _t: None,
        finish_with_success=lambda animate=True: calls.append(("success", animate)),
        finish_with_error=lambda err: calls.append(("error", str(err))),
        finish_with_cancelled=lambda: calls.append(("cancelled",)),
    )
    monkeypatch.setattr("codepulse.model_scope.execution_source", lambda _app: "test")
    asyncio.run(tui_stream.consume_stream(app))
    assert calls == [("success", True)]
    retry_notices = [item for item in notices if item[1] == "retry"]
    assert len(retry_notices) == 1


def test_i5_server_rejects_excess_concurrent_turns_with_429(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({"providers": []}), encoding="utf-8")
    state = ServerState(
        token="tok",
        extra_projects=[proj],
        allowed_hosts={"testserver"},
        user_config_file=cfg,
        max_active_turns=1,
    )
    from codepulse.server.turn_hub import make_turn_key

    state.hub.reserve(make_turn_key(proj, "sess-busy"))
    client = TestClient(create_app(state))
    headers = {"Authorization": "Bearer tok"}

    # New session hits concurrency cap -> 429 with Retry-After.
    res = client.post(
        "/api/sessions/sess-other/messages",
        json={"project": str(proj), "prompt": "hi"},
        headers=headers,
    )
    assert res.status_code == 429
    assert res.headers.get("retry-after") == "5"
    assert res.json()["max_active_turns"] == 1

    # Same active session still reports 409 conflict instead of 429.
    res_same = client.post(
        "/api/sessions/sess-busy/messages",
        json={"project": str(proj), "prompt": "hi"},
        headers=headers,
    )
    assert res_same.status_code == 409

    # Health and metrics expose rejection counter, capacity, handles, and private memory.
    h = client.get("/api/health").json()
    assert h["max_active_turns"] == 1
    assert h["rejected_turns_total"] == 1
    if os.name == "nt":
        assert isinstance(h["open_handles"], int) and h["open_handles"] > 0
        assert isinstance(h["private_bytes"], int) and h["private_bytes"] > 0
    m = client.get("/api/metrics", headers=headers).json()
    assert m["max_active_turns"] == 1
    assert m["rejected_turns_total"] == 1
    assert m["runtime_pool_size"] == 0
    prom = client.get("/api/metrics?format=prometheus", headers=headers).text
    assert "codepulse_rejected_turns_total 1" in prom
    assert "codepulse_max_active_turns 1" in prom
    assert "codepulse_runtime_pool_size 0" in prom
    if os.name == "nt":
        assert "codepulse_process_private_bytes " in prom
        assert "codepulse_open_handles " in prom


def test_i2_shared_ssl_context_lazy_summary_and_anthropic_loopback(monkeypatch):
    import httpx
    from codepulse.config import ProviderConfig
    from codepulse.llm import (
        Request,
        client_options,
        lazy_summary_provider_for,
        sdk_client_options,
        shared_ssl_context,
        stream_request,
    )
    from codepulse.llm.anthropic_provider import AnthropicProvider
    from codepulse.runtime_services import close_provider

    ctx1 = shared_ssl_context(httpx)
    ctx2 = shared_ssl_context(httpx)
    assert ctx1 is not None and ctx1 is ctx2

    remote_cfg = ProviderConfig(
        name="r",
        protocol="openai-compat",
        api_key="sk-test-placeholder-123456",
        model="deepseek-v4.1-flash-1214",
        base_url="https://example.invalid/v1",
        timeout=15.0,
        params={"reasoning_effort": "low", "extra_body": {"enable_thinking": True}},
    )
    assert "http_client" not in client_options(remote_cfg)
    opts = sdk_client_options(remote_cfg, http_module=httpx)
    hc = opts["http_client"]
    try:
        assert getattr(hc, "_codepulse_owned", False) is True
        assert hc.follow_redirects is False
    finally:
        asyncio.run(hc.aclose())

    # Lazy summary provider defers SDK construction until stream_request runs.
    built: list[ProviderConfig] = []
    closed: list[str] = []

    class _FakeReal:
        name = "r"
        model = "deepseek-v4.1-flash-1214"
        context_window = 100_000
        reasoning_label = ""
        capabilities = frozenset()
        _endpoint_host = "example.invalid"
        _max_concurrency = None
        _client = None

        async def stream(self, _request):
            yield TextDelta("summary")
            yield StreamEnd()

        async def close(self):
            closed.append("real")

    monkeypatch.setattr("codepulse.llm.new_provider", lambda cfg: (built.append(cfg) or _FakeReal()))
    lazy = lazy_summary_provider_for(remote_cfg)
    assert lazy is not None
    assert built == []
    assert lazy.context_window > 0
    assert lazy.model == remote_cfg.model
    # Closing before first use is a free no-op.
    asyncio.run(close_provider(lazy))
    assert built == [] and closed == []

    async def use_and_close():
        items = [ev async for ev in stream_request(lazy, Request())]
        assert any(isinstance(ev, TextDelta) and ev.text == "summary" for ev in items)
        await close_provider(lazy)

    asyncio.run(use_and_close())
    assert len(built) == 1 and closed == ["real"]

    # Anthropic loopback provider constructs cleanly with httpx2 AsyncClient.
    anth_cfg = ProviderConfig(
        name="a",
        protocol="anthropic",
        api_key="sk-test-placeholder-123456",
        model="claude-sonnet-4-5",
        base_url="http://127.0.0.1:9",
        timeout=5.0,
    )
    anth = AnthropicProvider(anth_cfg)
    asyncio.run(close_provider(anth))


def test_i3_prune_session_traces_preserves_history_and_active_trace(tmp_path):
    from codepulse.request_trace import prune_session_traces

    sessions_root = tmp_path / ".codepulse" / "sessions"
    s_old = sessions_root / "s-old"
    s_mid = sessions_root / "desktop" / "s-mid"
    s_active = sessions_root / "s-active"
    for d in (s_old, s_mid, s_active):
        d.mkdir(parents=True)
        (d / "conversation.jsonl").write_text('{"role":"user","content":"keep"}\n', encoding="utf-8")
        (d / "usage.json").write_text("{}", encoding="utf-8")

    old_req = s_old / "requests.jsonl"
    old_req.write_bytes(b"a" * 100)
    os.utime(old_req, (1_000.0, 1_000.0))

    mid_prev = s_mid / "requests.jsonl.prev"
    mid_prev.write_bytes(b"b" * 120)
    os.utime(mid_prev, (100_000.0, 100_000.0))

    mid_payload = s_mid / "payload-trace.jsonl"
    mid_payload.write_bytes(b"c" * 120)
    os.utime(mid_payload, (100_100.0, 100_100.0))

    active_req = s_active / "requests.jsonl"
    active_req.write_bytes(b"d" * 200)
    os.utime(active_req, (1_000.0, 1_000.0))

    removed = prune_session_traces(
        sessions_root,
        active_paths=(active_req,),
        max_total_bytes=350,
        max_age_days=1.0,
        now=100_200.0,
    )
    assert removed == 2
    assert not old_req.exists()
    assert not mid_prev.exists()
    assert mid_payload.exists()
    assert active_req.exists()
    for d in (s_old, s_mid, s_active):
        assert (d / "conversation.jsonl").exists()
        assert (d / "usage.json").exists()


def test_i1_real_loopback_http_turn_releases_graph_and_exposes_active_pool(tmp_path, monkeypatch):
    from contextlib import aclosing
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    class _SSEHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(n).decode("utf-8"))
            has_tool_res = any(m.get("role") == "tool" for m in body.get("messages", []))
            if not has_tool_res and body.get("tools"):
                chunks = [
                    {
                        "id": "c1",
                        "model": "m1",
                        "choices": [{
                            "index": 0,
                            "delta": {
                                "role": "assistant",
                                "tool_calls": [{
                                    "index": 0,
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {"name": "read", "arguments": json.dumps({"path": "a.txt"})},
                                }],
                            },
                            "finish_reason": None,
                        }],
                    },
                    {
                        "id": "c1",
                        "model": "m1",
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                        "usage": {"prompt_tokens": 50, "completion_tokens": 10},
                    },
                ]
            else:
                chunks = [
                    {"id": "c2", "model": "m1", "choices": [{"index": 0, "delta": {"role": "assistant", "content": "OK"}, "finish_reason": None}]},
                    {"id": "c2", "model": "m1", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 60, "completion_tokens": 2}},
                ]
            raw = ("".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _SSEHandler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        cp_home = tmp_path / "home"
        cp_home.mkdir()
        proj = tmp_path / "proj"
        proj.mkdir()
        (proj / "a.txt").write_text("hello\n", encoding="utf-8")
        monkeypatch.setenv("CODEPULSE_HOME", str(cp_home))
        cfg = {
            "providers": [{
                "name": "local",
                "protocol": "openai-compat",
                "model": "m1",
                "base_url": f"http://127.0.0.1:{port}/v1",
                "api_key": "sk-test-placeholder-123456",
                "timeout": 10,
            }],
            "default_provider": "local",
        }
        (cp_home / "config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")

        async def _allow(_req):
            return "allow_once"

        async def exercise():
            pool = ProjectRuntimePool(max_projects=3, idle_ttl_seconds=60.0)
            # Warmup once
            w_conv = Conversation()
            w_conv.add_user("read a.txt")
            w_svc, w_cl = build_session_service(SessionBuildSpec(
                cwd=proj, model="local", permission_mode="bypassPermissions",
                permission_prompt=_allow, conversation=w_conv, enable_subagents=True,
                enable_mcp=False, runtime_pool=pool,
            ))
            async with aclosing(w_svc.run_turn()) as st:
                async for ev in st:
                    if ev.done:
                        break
            await w_cl()
            del w_conv, w_svc, w_cl

            gc.collect()
            gc.disable()
            try:
                conv = Conversation()
                conv.add_user("read a.txt")
                svc, cl = build_session_service(SessionBuildSpec(
                    cwd=proj, model="local", permission_mode="bypassPermissions",
                    permission_prompt=_allow, conversation=conv, enable_subagents=True,
                    enable_mcp=False, runtime_pool=pool,
                ))
                refs = {k: weakref.ref(o) for k, o in [
                    ("svc", svc), ("agent", svc.agent), ("ctrl", svc.controller),
                    ("prov", svc.agent.provider), ("reg", svc.agent.registry),
                ]}
                saw_active_conn = False
                async with aclosing(svc.run_turn()) as st:
                    async for ev in st:
                        if ev.text:
                            http_pool = svc.agent.provider._client._client._transport._pool
                            if "1 active" in repr(http_pool):
                                saw_active_conn = True
                        if ev.done:
                            break
                assert saw_active_conn
                del conv, svc
                await cl()
                del cl
                assert {k: (r() is not None) for k, r in refs.items()} == {k: False for k in refs}
            finally:
                gc.enable()
                await pool.close_all()
                gc.collect()

        asyncio.run(exercise())
    finally:
        srv.shutdown()
        srv.server_close()
