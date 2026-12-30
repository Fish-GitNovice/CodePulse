"""Pure-core tests for headless JSONL protocol server, client, and event serialization."""
from __future__ import annotations

import asyncio
import io
import json
from types import SimpleNamespace

import pytest

from codepulse.agent import headless_runtime as hr
from codepulse.agent.events import ToolEvent, ToolPhase
from codepulse.agent.steering import SteerResult
from codepulse.agent.types import Event, PlanMode, RetryStatus
from codepulse.config import project_config_path
from codepulse.conversation import Conversation
from codepulse.tool.base import Result


def test_event_to_dict_serializes_all_optional_fields():
    compact = SimpleNamespace(kind="auto", stage="after", before_tokens=100, after_tokens=40, error="ok")
    plan = SimpleNamespace(steps=[1, 2, 3])
    tool = ToolEvent(
        tool_id="t1",
        name="read",
        arguments={"path": "a.py"},
        phase=ToolPhase.END,
        execution_status="completed",
        approval_status="approved",
        started_at=1.5,
        duration_ms=12,
        result=Result("hello", is_error=False, code="ok", truncated=True),
    )
    ev = Event(
        text="hi",
        thinking="hmm",
        tool=tool,
        commit=True,
        done=True,
        err=ValueError("bad"),
        iteration=2,
        input_tokens=10,
        output_tokens=5,
        cache_read=2,
        cache_write=1,
        input_includes_cache=True,
        stop_reason="end_turn",
        reset_text=True,
        compact=compact,
        notice="careful",
        notice_kind="info",
        retry=RetryStatus(reason="rate_limit", attempt=1, limit=3, retry_at=5.0),
        outcome="answered",
        text_done=True,
        user_message="go",
        user_history_index=0,
        steering_id="st-1",
        plan=plan,
        usage_by_category={"system": 100},
        context_used=120,
        context_size=1000,
    )
    out = hr.event_to_dict(ev)
    assert out["text"] == "hi"
    assert out["thinking"] == "hmm"
    assert out["tool"]["result"]["truncated"] is True
    assert out["commit"] is True and out["done"] is True
    assert out["error"] == {"type": "ValueError", "message": "bad"}
    assert out["usage"]["output_tokens"] == 5
    assert out["compact"]["after_tokens"] == 40
    assert out["retry"]["attempt"] == 1
    assert out["plan_steps"] == 3
    assert out["steering_id"] == "st-1"
    assert out["context_size"] == 1000


def test_headless_protocol_server_turn_permissions_cancel_and_serve_jsonl():
    class _StubAgent:
        def __init__(self, cwd: str):
            self.cwd = cwd
            self.steers: list[str] = []
            self.server: hr.HeadlessProtocolServer | None = None

        async def run(self, conv: Conversation, mode: PlanMode = PlanMode.NORMAL):
            assert self.server is not None
            decision = await self.server.request_permission(
                SimpleNamespace(tool_name="write", reason="need write", arguments={"path": "x.txt"})
            )
            yield Event(text=f"{mode.value}:{decision}:{len(conv.history)}", text_done=True)
            yield Event(done=True, outcome="answered", task_status="partial", stop_reason="end_turn")

        def steer(self, text: str, *, images=(), attachment_context: str = "") -> SteerResult:
            self.steers.append(text)
            return SteerResult(steered=True, reason="queued", steering_id="st-9")

        def unsteer(self, identity: str) -> bool:
            return identity == "st-9"

    async def exercise():
        agent = _StubAgent("/repo")
        service = hr.CoreSessionService(agent, Conversation())
        frames: list[dict] = []
        server = hr.HeadlessProtocolServer(service, frames.append)
        agent.server = server

        seen_sink: list[Event] = []
        collected = [ev async for ev in service.run_turn(None, sink=seen_sink.append)] if False else []
        assert collected == [] and seen_sink == []

        assert await server.handle_line("   ") is True
        assert await server.handle_line("{bad json") is True
        assert await server.handle_line("[1, 2]") is True
        assert frames[-1]["ok"] is False and "invalid_request" in frames[-1]["error"]

        await server.handle_line(json.dumps({"id": 1, "op": "ping"}))
        assert frames[-1]["cwd"] == "/repo"

        await server.handle_line(json.dumps({"id": 2, "op": "steer", "text": "focus"}))
        assert frames[-1]["steering_id"] == "st-9"
        await server.handle_line(json.dumps({"id": 3, "op": "unsteer", "identity": "st-9"}))
        assert frames[-1]["ok"] is True

        # Start non-blocking run_turn -> triggers permission_request -> reply -> complete
        await server.handle_line(json.dumps({"id": 4, "op": "run_turn", "prompt": "hi", "mode": "plan"}), await_turn=False)
        for _ in range(30):
            if any(f.get("type") == "permission_request" for f in frames):
                break
            await asyncio.sleep(0.01)
        perm_req = next(f for f in frames if f.get("type") == "permission_request")
        assert perm_req["path"] == "x.txt"

        await server.handle_line(json.dumps({"id": 5, "op": "status"}))
        assert frames[-1]["running"] is True and frames[-1]["pending_permissions"] == 1

        # A late client timeout for a previous turn must not deny the current permission request.
        await server.handle_line(json.dumps({"id": 50, "op": "cancel", "turn_id": 3}))
        assert frames[-1]["cancelled"] is False

        # Reject duplicate concurrent run_turn cleanly
        await server.handle_line(json.dumps({"id": 6, "op": "run_turn", "prompt": "dup"}), await_turn=False)
        assert frames[-1]["error"] == "turn_already_running"

        await server.handle_line(json.dumps({"id": 7, "op": "permission_reply", "permission_id": perm_req["permission_id"], "decision": "allow_once"}))
        await server.wait_pending_turn()
        done_resp = next(f for f in frames if f.get("type") == "response" and f.get("id") == 4)
        assert done_resp["ok"] is False
        assert done_resp["error"] == "partial"
        assert (done_resp["outcome"], done_resp["task_status"]) == ("answered", "partial")
        assert server.last_turn_ok is False

        await server.handle_line(json.dumps({"id": 8, "op": "unknown_thing"}))
        assert "unknown_op" in frames[-1]["error"]
        assert await server.handle_line(json.dumps({"id": 9, "op": "shutdown"})) is False

        # Test serve_jsonl reading stream + EOF wait_pending_turn
        buf_in = io.StringIO(json.dumps({"id": 10, "op": "ping"}) + "\n" + json.dumps({"id": 11, "op": "shutdown"}) + "\n")
        buf_out = io.StringIO()
        held: list[hr.HeadlessProtocolServer] = []
        await hr.serve_jsonl(service, buf_in, buf_out, on_server=held.append)
        assert len(held) == 1
        assert '"op": "ping"' in buf_out.getvalue()

    asyncio.run(exercise())


def test_headless_subprocess_client_end_to_end_echo_daemon(tmp_path):
    events: list[dict] = []
    with hr.HeadlessSubprocessClient(tmp_path, extra_args=["--echo-only"]) as client:
        pong = client.ping()
        assert pong["ok"] is True
        st = client.status()
        assert st["ok"] is True and st["running"] is False
        st_res = client.steer("hello")
        assert st_res["ok"] is True
        unst = client.unsteer("probe")
        assert unst["ok"] is False
        turn = client.run_turn("ping turn", mode="plan", on_event=events.append)
        assert turn["ok"] is True
        assert any("echo:1:plan" in ev.get("text", "") for ev in events)
        assert client.cancel()["ok"] is True

    # After process exit, further calls raise RuntimeError cleanly
    with pytest.raises(RuntimeError):
        client.ping()


def test_build_daemon_service_and_echo_main(tmp_path, monkeypatch):
    import io as _io
    import codepulse.config as cfg_mod

    cfg = project_config_path(tmp_path)
    cfg.parent.mkdir(parents=True, exist_ok=True)
    with pytest.raises(cfg_mod.ConfigError):
        hr._build_daemon_service(tmp_path)

    with monkeypatch.context() as scoped:
        scoped.setattr(cfg_mod, "load_effective", lambda _cwd: SimpleNamespace(providers=[]))
        with pytest.raises(RuntimeError, match="尚未配置"):
            hr._build_daemon_service(tmp_path)

    cfg.write_text(
        "providers:\n"
        "  - name: Primary\n"
        "    protocol: openai\n"
        "    api_key: local-key\n"
        "    model: demo-model\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="未找到模型"):
        hr._build_daemon_service(tmp_path, model="nonexistent")

    with pytest.raises(ValueError, match="尚未确认"):
        hr._build_daemon_service(tmp_path, model="primary")
    cfg_mod.config_trust.remember_sections(None, tmp_path, {}, cfg_mod._read_config_mapping(cfg), {"providers"})
    service, cleanup = hr._build_daemon_service(tmp_path, model="primary", permission_mode="acceptEdits", max_turns=3)
    assert service.agent.cwd == str(tmp_path)
    assert "ask_user" in service.agent.denied_tools
    asyncio.run(cleanup())

    monkeypatch.setattr("sys.stdin", _io.StringIO(json.dumps({"id": 1, "op": "shutdown"}) + "\n"))
    monkeypatch.setattr("sys.stdout", _io.StringIO())
    assert hr.main(["--cwd", str(tmp_path), "--echo-only"]) == 0
