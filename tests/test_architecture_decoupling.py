"""Tests for core protocol decoupling, centralized policy helpers, and startup extraction."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from codepulse.agent import Agent, CoreAgentProtocol
from codepulse.config import MCPServerConfig
from codepulse.desktop.desktop_glass import configure_desktop_gc
from codepulse.mcp.trust import trusted_mcp_config
from codepulse.permission.rule import is_safe_local_open_target
from codepulse.public_http import classify_browser_host, is_safe_markdown_href
from codepulse.tool import new_default_registry


def test_core_agent_protocol_and_runner_helpers(tmp_path):
    provider = SimpleNamespace(name="mock", model="m", protocol="openai")
    agent = Agent(provider, new_default_registry(tmp_path), cwd=str(tmp_path))
    assert isinstance(agent, CoreAgentProtocol)


def test_centralized_core_security_policies(tmp_path):
    assert classify_browser_host("169.254.169.254", resolve=False) == "metadata"
    assert classify_browser_host("127.0.0.1", resolve=False) == "local"
    assert classify_browser_host("8.8.8.8", resolve=False) == "public"

    assert is_safe_markdown_href("https://example.com/a") is True
    assert is_safe_markdown_href("#section") is True
    assert is_safe_markdown_href(r"\attacker\share") is False
    assert is_safe_markdown_href("//attacker/share") is False
    assert is_safe_markdown_href("ms-msdt:/id") is False

    assert is_safe_local_open_target(Path("report.pdf")) is True
    assert is_safe_local_open_target(Path("payload.exe")) is False
    assert is_safe_local_open_target(r"\\attacker\share\doc.pdf") is False

    (tmp_path / ".codepulse.yaml").write_text(
        "mcp_servers:\n  proj:\n    type: stdio\n    command: python\n",
        encoding="utf-8",
    )
    cfg = MCPServerConfig(name="proj", type="stdio", command="python")
    assert trusted_mcp_config(cfg, tmp_path, trust_path=tmp_path / "trust.yaml") is False


def test_desktop_gc_config_threshold():
    thresholds = configure_desktop_gc()
    assert thresholds[0] >= 2000 and thresholds[1] >= 15 and thresholds[2] >= 30


def test_headless_protocol_server_and_event_serialization(tmp_path):
    import asyncio
    import json
    from codepulse.agent import CoreSessionService, Event, HeadlessProtocolServer, ToolEvent, ToolPhase, event_to_dict
    from codepulse.conversation import Conversation
    from codepulse.tool import Result

    class FakeHeadlessAgent:
        cwd = str(tmp_path)

        async def run(self, conv, mode=None):
            yield Event(thinking="reasoning step")
            yield Event(tool=ToolEvent("t1", "read", {"path": "a.py"}, ToolPhase.END, Result("ok")))
            yield Event(text="done answer", text_done=True)
            yield Event(done=True, outcome="answered", stop_reason="end_turn")

        def steer(self, text, *, images=(), attachment_context=""):
            return SimpleNamespace(steered=True, reason="accepted", steering_id="s1")

        def unsteer(self, identity):
            return identity == "s1"

    agent = FakeHeadlessAgent()
    assert isinstance(agent, CoreAgentProtocol)
    conv = Conversation()
    service = CoreSessionService(agent, conv)
    emitted = []
    server = HeadlessProtocolServer(service, emitted.append)

    async def scenario():
        assert await server.handle_line(json.dumps({"id": 1, "op": "ping"})) is True
        assert await server.handle_line(json.dumps({"id": 2, "op": "run_turn", "prompt": "hi"})) is True
        assert await server.handle_line(json.dumps({"id": 3, "op": "steer", "text": "more"})) is True
        assert await server.handle_line(json.dumps({"id": 4, "op": "unsteer", "identity": "s1"})) is True
        assert await server.handle_line(json.dumps({"id": 5, "op": "shutdown"})) is False

    asyncio.run(scenario())
    assert conv.history[0].content == "hi"
    events = [item["event"] for item in emitted if item.get("type") == "event"]
    assert [e.get("thinking") or e.get("text") or e.get("tool", {}).get("name") or e.get("outcome") for e in events] == [
        "reasoning step", "read", "done answer", "answered"
    ]
    serialized = event_to_dict(Event(text="hi", notice="heads up", notice_kind="retry", iteration=2))
    assert serialized["text"] == "hi" and serialized["notice"] == "heads up" and serialized["iteration"] == 2


def test_headless_subprocess_client_end_to_end(tmp_path):
    import sys
    from codepulse.agent.contracts import HeadlessSubprocessClient

    with HeadlessSubprocessClient(
        tmp_path,
        python_executable=sys.executable,
        extra_args=("--echo-only",),
    ) as client:
        pong = client.ping()
        assert pong["ok"] is True
        st = client.status()
        assert st["ok"] is True and st["running"] is False and st["history_len"] == 0
        events = []
        turn_resp = client.run_turn("hello daemon", on_event=events.append)
        assert turn_resp["ok"] is True
        assert any(ev.get("text") == "echo:1:normal" for ev in events)
        steer_resp = client.steer("adjust step")
        assert steer_resp["ok"] is True and steer_resp["steering_id"] == "probe"


def test_headless_protocol_server_concurrent_cancel_and_permission_rpc(tmp_path):
    import asyncio
    import io
    import json
    from codepulse.agent import CoreSessionService, Event, HeadlessProtocolServer
    from codepulse.agent.headless_runtime import serve_jsonl
    from codepulse.conversation import Conversation

    class BlockingPermissionAgent:
        cwd = str(tmp_path)

        def __init__(self) -> None:
            self.server: HeadlessProtocolServer | None = None
            self.decisions: list[str] = []

        async def run(self, conv, mode=None):
            assert self.server is not None
            decision = await self.server.request_permission(
                SimpleNamespace(tool_name="run", command="echo 1", reason="confirm", options=("allow", "deny"))
            )
            self.decisions.append(decision)
            yield Event(text=f"decision:{decision}", text_done=True)
            yield Event(done=True, outcome="answered", stop_reason="end_turn")

        def steer(self, text, *, images=(), attachment_context=""):
            return SimpleNamespace(steered=True, reason="accepted", steering_id="s1")

        def unsteer(self, identity):
            return False

    agent = BlockingPermissionAgent()
    service = CoreSessionService(agent, Conversation())
    out_buf = io.StringIO()

    class AsyncQueueReader:
        def __init__(self) -> None:
            self._lines: list[str] = [
                json.dumps({"id": 1, "op": "run_turn", "prompt": "check"}) + "\n",
            ]
            self._idx = 0

        def readline(self) -> str:
            if self._idx == 1:
                # Wait briefly until permission_request appears in out_buf before replying
                import time

                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    for raw in out_buf.getvalue().splitlines():
                        frame = json.loads(raw)
                        if frame.get("type") == "permission_request":
                            self._lines.append(
                                json.dumps({
                                    "id": 2,
                                    "op": "permission_reply",
                                    "permission_id": frame["permission_id"],
                                    "decision": "allow",
                                })
                                + "\n"
                            )
                            self._lines.append(json.dumps({"id": 3, "op": "shutdown"}) + "\n")
                            break
                    if len(self._lines) > 1:
                        break
                    time.sleep(0.02)
            if self._idx >= len(self._lines):
                return ""
            line = self._lines[self._idx]
            self._idx += 1
            return line

    def _bind_server(srv: HeadlessProtocolServer) -> None:
        agent.server = srv

    asyncio.run(serve_jsonl(service, AsyncQueueReader(), out_buf, on_server=_bind_server))
    frames = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
    assert agent.decisions == ["allow"]
    assert any(f.get("type") == "event" and f["event"].get("text") == "decision:allow" for f in frames)
    assert any(f.get("type") == "response" and f.get("op") == "run_turn" and f.get("ok") is True for f in frames)


def test_headless_subprocess_client_concurrent_cancel_mid_turn(tmp_path):
    import sys
    import threading
    from codepulse.agent.contracts import HeadlessSubprocessClient

    script = tmp_path / "slow_daemon.py"
    script.write_text(
        "import asyncio, sys\n"
        "from pathlib import Path\n"
        "from codepulse.agent.headless_runtime import CoreSessionService, serve_jsonl\n"
        "from codepulse.agent.types import Event, PlanMode\n"
        "from codepulse.conversation import Conversation\n"
        "class SlowAgent:\n"
        "    def __init__(self, cwd): self.cwd = str(cwd)\n"
        "    async def run(self, conv, mode=PlanMode.NORMAL):\n"
        "        yield Event(text='started')\n"
        "        await asyncio.sleep(5.0)\n"
        "        yield Event(done=True, outcome='answered', stop_reason='end_turn')\n"
        "    def steer(self, text, **kw): raise AssertionError('unused')\n"
        "    def unsteer(self, identity): return False\n"
        "asyncio.run(serve_jsonl(CoreSessionService(SlowAgent(sys.argv[1]), Conversation()), sys.stdin, sys.stdout))\n",
        encoding="utf-8",
    )

    client = HeadlessSubprocessClient(
        tmp_path,
        command=[sys.executable, str(script), str(tmp_path)],
    )
    started = threading.Event()
    events = []
    turn_result = {}

    def on_event(ev):
        events.append(ev)
        if ev.get("text") == "started":
            started.set()

    def run_bg():
        turn_result["resp"] = client.run_turn("go", on_event=on_event)

    try:
        t = threading.Thread(target=run_bg, daemon=True)
        t.start()
        assert started.wait(timeout=5.0), "daemon turn did not emit initial event"
        cancel_resp = client.cancel()
        assert cancel_resp["ok"] is True and cancel_resp["cancelled"] is True
        t.join(timeout=5.0)
        assert not t.is_alive()
        assert turn_result["resp"]["ok"] is False
        assert turn_result["resp"]["error"] == "cancelled"
    finally:
        assert client.close() == 0

