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

    client = HeadlessSubprocessClient(
        tmp_path,
        python_executable=sys.executable,
        extra_args=("--echo-only",),
    )
    try:
        pong = client.ping()
        assert pong["ok"] is True
        events = []
        turn_resp = client.call("run_turn", prompt="hello daemon", on_event=events.append)
        assert turn_resp["ok"] is True
        assert any(ev.get("text") == "echo:1:normal" for ev in events)
        steer_resp = client.request("steer", text="adjust step")
        assert steer_resp["ok"] is True and steer_resp["steering_id"] == "probe"
    finally:
        rc = client.close()
        assert rc == 0

