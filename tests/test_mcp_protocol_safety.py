"""Streamable HTTP handshake and bounded paginated discovery contracts."""
import asyncio
import io
import json
from types import SimpleNamespace

import pytest

from codepulse.mcp import client as module


def config():
    return SimpleNamespace(type="http", name="test", url="https://mcp.invalid", headers={})


@pytest.mark.parametrize("repeat", [False, True])
def test_http_notifies_initialized_before_paginated_tool_discovery(monkeypatch, repeat):
    calls = []
    class Transport:
        def __init__(self, config):
            pass

        async def request(self, payload):
            calls.append(payload)
            if payload["method"] == "initialize":
                result = {"protocolVersion": "2025-11-25"}
            elif payload["method"] == "notifications/initialized":
                assert "id" not in payload
                return {}
            else:
                assert calls[1]["method"] == "notifications/initialized"
                page = payload["params"].get("cursor")
                result = {"tools": [{"name": "second" if page else "first"}]}
                if not page or repeat:
                    result["nextCursor"] = "page2"
            return {"id": payload["id"], "result": result}

    monkeypatch.setattr(module, "_HTTPTransport", Transport)
    client = module.MCPClient(config())
    if repeat:
        with pytest.raises(module.MCPError, match="repeated cursor"):
            asyncio.run(client.connect())
    else:
        assert [tool.name for tool in asyncio.run(client.connect())] == ["first", "second"]
        assert calls[-1]["params"] == {"cursor": "page2"}


def test_http_notification_accepts_empty_acknowledgment_and_keeps_session(monkeypatch):
    class Response:
        headers = {"Mcp-Session-Id": "session"}
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def read(self, *args):
            raise AssertionError("202 notification acknowledgment has no JSON response")

    monkeypatch.setattr(module, "urlopen", lambda *args, **kwargs: Response())
    transport = module._HTTPTransport(config())
    assert asyncio.run(transport.request({"jsonrpc": "2.0", "method": "notifications/initialized"})) == {}
    assert transport.session_id == "session"


def test_http_sse_returns_at_matching_event_without_waiting_for_eof(monkeypatch):
    class Response(io.BytesIO):
        headers = {"Content-Type": "text/event-stream"}
        def readline(self, *args):
            if self.tell() == len(self.getvalue()):
                raise AssertionError("must not wait for EOF on an open SSE connection")
            return super().readline(*args)
        def read(self, *args):
            raise AssertionError("SSE must be read incrementally")

    data = b': heartbeat\n\ndata: {"jsonrpc":"2.0","method":"notification"}\n\n'
    data += b'data: {"jsonrpc":"2.0",\ndata: "id":7,"result":{"ok":true}}\n\n'
    monkeypatch.setattr(module, "urlopen", lambda *args, **kwargs: Response(data))
    response = asyncio.run(module._HTTPTransport(config()).request({"id": 7, "method": "tools/list"}))
    assert response["result"] == {"ok": True}
