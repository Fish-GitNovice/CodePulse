import asyncio
import json
import sys
import textwrap

import yaml

from codepulse.config import load_mcp_servers
from codepulse.mcp import MCPManager
from codepulse.mcp.client import MCPError, _HTTPTransport, _StdioTransport
from codepulse.permission import PermissionEngine
from codepulse.tool import new_default_registry


def test_stdio_cleanup_drains_pipes_if_child_exits_at_kill_boundary():
    class Stdin:
        drained = False
        def is_closing(self):
            return False
        def close(self):
            pass
        async def wait_closed(self):
            self.drained = True
    class Stdout:
        drained = False
        async def read(self, size):
            self.drained = True
            return b''
    class Process:
        returncode = None
        stdin, stdout = Stdin(), Stdout()
        waits = 0
        async def wait(self):
            self.waits += 1
            if self.waits == 1:
                raise TimeoutError()
            return self.returncode
        def kill(self):
            self.returncode = 0
            raise ProcessLookupError()
    transport = _StdioTransport(type('Config', (), {'name': 'fake'})())
    process = transport.process = Process()
    asyncio.run(transport.close())
    assert process.waits == 2 and process.stdin.drained and process.stdout.drained
    assert transport.process is None


def test_mcp_configured_call_timeout_and_invalid_values(tmp_path):
    from codepulse.mcp.client import MCPClient, MCPTool, MCPToolInfo
    from codepulse.mcp.manager import LazyMCPTool

    (tmp_path / ".codepulse.yaml").write_text(
        "mcp_servers:\n  slow: {type: stdio, command: local, call_timeout: 240}\n"
        "  bad: {type: stdio, command: local, call_timeout: .nan}\n", encoding="utf-8")
    servers = load_mcp_servers(tmp_path, user_config=tmp_path / "user.yaml", include_plugins=False)
    assert len(servers) == 1 and servers[0].call_timeout == 240
    config = servers[0]
    info = MCPToolInfo("run", "", {}, False)
    assert MCPTool(MCPClient(config), info).timeout > config.call_timeout
    assert LazyMCPTool(MCPManager(servers), config, info).timeout > config.call_timeout


def test_close_during_mcp_connect_never_repopulates_clients(monkeypatch):
    from codepulse.config import MCPServerConfig
    from codepulse.mcp.client import MCPClient

    async def check():
        started, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def connect(self):
            started.set()
            await release.wait()

        async def close(self):
            closed.set()

        monkeypatch.setattr(MCPClient, "connect", connect)
        monkeypatch.setattr(MCPClient, "close", close)
        manager = MCPManager([MCPServerConfig("late", "stdio", command="local")])
        task = asyncio.create_task(manager.ensure_connected("late"))
        await asyncio.wait_for(started.wait(), 2)
        await manager.close()
        release.set()
        assert await task is None
        assert closed.is_set() and not manager.clients
        assert await manager.ensure_connected("late", force=True) is None

    asyncio.run(check())


def test_mcp_config_merges_and_expands_only_secret_values(monkeypatch, tmp_path):
    monkeypatch.setenv("MCP_TOKEN", "secret")
    user = tmp_path / "user.yaml"
    user.write_text("mcp_servers:\n  docs:\n    type: http\n    url: https://user.invalid\n    headers: {Authorization: 'Bearer ${MCP_TOKEN}'}\n", encoding="utf-8")
    (tmp_path / ".codepulse.yaml").write_text("mcp_servers:\n  docs:\n    type: http\n    url: https://project.invalid\n  local:\n    type: stdio\n    command: literal-${MCP_TOKEN}\n    args: ['${MCP_TOKEN}']\n", encoding="utf-8")
    servers = load_mcp_servers(tmp_path, user_config=user)
    assert [(item.name, item.type) for item in servers] == [("docs", "http"), ("local", "stdio")]
    assert servers[0].url == "https://project.invalid"
    assert servers[1].command == "literal-${MCP_TOKEN}"
    assert servers[1].args == ("${MCP_TOKEN}",)


def test_http_mcp_url_rejects_non_http_schemes_and_credentials(tmp_path, capsys):
    payload = {
        "mcp_servers": {
            "file": {"type": "http", "url": "file:///C:/Windows/win.ini"},
            "data": {"type": "http", "url": "data:text/plain,hello"},
            "credentials": {"type": "http", "url": "https://user:pass@example.invalid"},
            "missing_host": {"type": "http", "url": "https:///path"},
            "ok": {"type": "http", "url": "http://127.0.0.1:3921/mcp"},
        }
    }
    (tmp_path / ".codepulse.yaml").write_text(yaml.safe_dump(payload), encoding="utf-8")
    servers = load_mcp_servers(tmp_path, user_config=tmp_path / "absent.yaml")
    assert [(item.name, item.url) for item in servers] == [("ok", "http://127.0.0.1:3921/mcp")]
    warnings = capsys.readouterr().err
    for name in ("file", "data", "credentials", "missing_host"):
        assert name in warnings


def test_client_rechecks_http_url_before_urlopen(tmp_path):
    from codepulse.config import MCPServerConfig

    async def check():
        manager = MCPManager([MCPServerConfig("bad", "http", url="file:///C:/Windows/win.ini")])
        assert await manager.connect_all() == []
        assert "bad" in manager.errors and "http(s)" in manager.errors["bad"]
        await manager.close()

    asyncio.run(check())


def _server_script() -> str:
    return textwrap.dedent(
        """
        import json, os, sys
        for line in sys.stdin:
            req = json.loads(line)
            method = req.get('method')
            if method == 'notifications/initialized':
                continue
            if method == 'initialize':
                result = {'protocolVersion': '2025-11-25', 'capabilities': {'tools': {}}, 'serverInfo': {'name': 'fake', 'version': '1'}}
            elif method == 'tools/list':
                result = {'tools': [
                    {'name': 'echo', 'description': 'echo text', 'inputSchema': {'type': 'object', 'properties': {'text': {'type': 'string'}}}, 'annotations': {'readOnlyHint': True}},
                    {'name': 'mutate', 'description': 'changes state', 'inputSchema': {'type': 'object'}},
                ]}
            elif method == 'tools/call':
                text = req.get('params', {}).get('arguments', {}).get('text', os.environ.get('MCP_VALUE', 'missing'))
                result = {'content': [{'type': 'text', 'text': text}, {'type': 'image', 'data': 'ignored'}]}
            else:
                result = {}
            print(json.dumps({'jsonrpc': '2.0', 'id': req.get('id'), 'result': result}), flush=True)
        """
    )


def test_stdio_mcp_discovers_calls_and_closes(tmp_path):
    async def check():
        manager = MCPManager([type("Config", (), {"name": "fake", "type": "stdio", "command": sys.executable, "args": ("-u", "-c", _server_script()), "env": {"MCP_VALUE": "from-env"}, "url": "", "headers": {}})()])
        tools = await manager.connect_all()
        assert [tool.name for tool in tools] == ["mcp__fake__echo", "mcp__fake__mutate"]
        result = await tools[0].execute({"text": "hello"})
        assert result.content == "hello" and not result.is_error
        registry = new_default_registry(tmp_path)
        for tool in tools:
            registry.register(tool)
        engine = PermissionEngine(tmp_path)
        engine.register_external_tool("mcp__fake__echo", True)
        engine.register_external_tool("mcp__fake__mutate", False)
        # readOnlyHint 只是 server 自我声明：不再自动放行，两类工具都需确认。
        assert engine.check("mcp__fake__echo", {}).code == "mcp_confirmation"
        assert engine.check("mcp__fake__mutate", {}).effect == "ask"
        await manager.close()
    asyncio.run(check())


def test_failed_server_isolated(tmp_path):
    async def check():
        bad = type("Config", (), {"name": "bad", "type": "stdio", "command": "definitely-not-a-real-mcp-server", "args": (), "env": {}, "url": "", "headers": {}})()
        manager = MCPManager([bad])
        assert await manager.connect_all() == []
        await manager.close()
    asyncio.run(check())


def test_mcp_permission_session_and_permanent_allow(tmp_path):
    name = "mcp__fake__mutate"
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / "user")
    engine.register_external_tool(name, read_only=False)
    assert engine.check(name, {}).effect == "ask"

    engine.allow_for_session(name, {})
    assert engine.check(name, {}).code == "session_allow"

    fresh = PermissionEngine(tmp_path, user_dir=tmp_path / "user")
    fresh.register_external_tool(name, read_only=False)
    fresh.allow_always(name, {})
    rule_file = tmp_path / ".codepulse" / "permissions.local.yaml"
    assert name in rule_file.read_text(encoding="utf-8")
    restored = PermissionEngine(tmp_path, user_dir=tmp_path / "user")
    restored.register_external_tool(name, read_only=False)
    assert restored.check(name, {}).code == "rule"


def test_allow_always_and_session_persist_for_mcp_tools(tmp_path):
    async def check():
        engine = PermissionEngine(tmp_path, user_dir=tmp_path / "home")
        engine.register_external_tool("mcp__fake__mutate", False)
        assert engine.check("mcp__fake__mutate", {}).effect == "ask"
        engine.allow_always("mcp__fake__mutate", {})
        assert engine.check("mcp__fake__mutate", {}).allowed
        reloaded = PermissionEngine(tmp_path, user_dir=tmp_path / "home")
        reloaded.register_external_tool("mcp__fake__mutate", False)  # 真实流程在 on_mount 重新注册
        reloaded.register_external_tool("mcp__fake__other", False)
        # Audit P0-1: allow_always binds MCP grants by exact parameter sha256 fingerprint.
        assert reloaded.check("mcp__fake__mutate", {}).allowed
        assert reloaded.check("mcp__fake__mutate", {"text": "任意参数"}).effect == "ask"
        assert reloaded.check("mcp__fake__other", {}).effect == "ask"
        engine2 = PermissionEngine(tmp_path, user_dir=tmp_path / "home")
        engine2.register_external_tool("mcp__fake__echo", True)
        engine2.register_external_tool("mcp__fake__mutate", False)
        engine2.allow_for_session("mcp__fake__mutate", {})
        assert engine2.check("mcp__fake__mutate", {}).allowed
    asyncio.run(check())


def test_hyphenated_mcp_tool_names_pass_permission(tmp_path):
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / "home")
    engine.register_external_tool("mcp__everything__get-sum", True)
    engine.register_external_tool("mcp__everything__toggle-simulated-logging", False)
    # 只读声明不再免确认；授权走 allow_always / 会话授权 / 规则。
    assert engine.check("mcp__everything__get-sum", {}).code == "mcp_confirmation"
    assert engine.check("mcp__everything__toggle-simulated-logging", {}).effect == "ask"
    engine.allow_always("mcp__everything__toggle-simulated-logging", {})
    assert engine.check("mcp__everything__toggle-simulated-logging", {}).allowed
    reloaded = PermissionEngine(tmp_path, user_dir=tmp_path / "home")
    reloaded.register_external_tool("mcp__everything__toggle-simulated-logging", False)
    assert reloaded.check("mcp__everything__toggle-simulated-logging", {}).allowed


def test_http_mcp_response_is_bounded(monkeypatch):
    import codepulse.mcp.client as client_module

    monkeypatch.setattr(client_module, "MAX_RESPONSE_BYTES", 8)

    class Response:
        headers = {"Content-Type": "application/json"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self, limit):
            assert limit == 9
            return b"x" * limit

    monkeypatch.setattr(client_module, "urlopen", lambda *args, **kwargs: Response())
    config = type("Config", (), {"url": "https://example.invalid", "headers": {}})()
    transport = _HTTPTransport(config)

    async def check():
        try:
            await transport.request({"jsonrpc": "2.0", "id": 1, "method": "tools/call"})
        except MCPError as exc:
            assert "exceeds 8 bytes" in str(exc)
        else:
            raise AssertionError("oversized HTTP response was accepted")

    asyncio.run(check())


def test_stdio_mcp_response_is_bounded(monkeypatch):
    import codepulse.mcp.client as client_module

    monkeypatch.setattr(client_module, "MAX_RESPONSE_BYTES", 8)

    class Stdin:
        def write(self, _data):
            pass

        async def drain(self):
            pass

    class Stdout:
        async def readline(self):
            return b"x" * 9

    config = type("Config", (), {"name": "fake"})()
    transport = _StdioTransport(config)
    transport.process = type("Process", (), {"stdin": Stdin(), "stdout": Stdout()})()

    async def check():
        try:
            await transport.request({"jsonrpc": "2.0", "id": 1, "method": "tools/call"})
        except MCPError as exc:
            assert "exceeds 8 bytes" in str(exc)
        else:
            raise AssertionError("oversized stdio response was accepted")

    asyncio.run(check())


def test_stdio_mcp_drains_noisy_stderr_and_surfaces_startup_failure():
    noisy_server = textwrap.dedent(
        """
        import sys
        sys.stderr.write("warning: startup banner\\n" * 4000)
        sys.stderr.flush()
        """
    ) + _server_script()
    failing_server = textwrap.dedent(
        """
        import sys
        sys.stderr.write("missing FIGMA_API_KEY\\n")
        sys.stderr.flush()
        sys.exit(1)
        """
    )

    async def check():
        noisy_cfg = type("Config", (), {
            "name": "noisy", "type": "stdio", "command": sys.executable,
            "args": ("-u", "-c", noisy_server), "env": {}, "url": "", "headers": {},
        })()
        manager = MCPManager([noisy_cfg])
        try:
            tools = await manager.connect_all()
            assert [tool.name for tool in tools] == ["mcp__noisy__echo", "mcp__noisy__mutate"]
        finally:
            await manager.close()

        failing_cfg = type("Config", (), {
            "name": "failing", "type": "stdio", "command": sys.executable,
            "args": ("-u", "-c", failing_server), "env": {}, "url": "", "headers": {},
        })()
        failing_manager = MCPManager([failing_cfg])
        try:
            assert await failing_manager.connect_all() == []
            assert "missing FIGMA_API_KEY" in failing_manager.errors["failing"]
        finally:
            await failing_manager.close()

    asyncio.run(check())


def _sample_png_base64() -> str:
    from io import BytesIO
    from PIL import Image

    buf = BytesIO()
    Image.new("RGBA", (4, 3), (12, 34, 56, 255)).save(buf, format="PNG")
    import base64
    return base64.b64encode(buf.getvalue()).decode("ascii")


def test_mcp_parses_image_resource_and_audio_content(monkeypatch):
    import base64
    from codepulse.config import MCPServerConfig
    from codepulse.mcp.client import MCPClient

    png_b64 = _sample_png_base64()
    monkeypatch.setenv("MCP_SECRET_TOKEN", "sk-secret-value-1234567890")
    from codepulse.secret_guard import register_secret, reset_registered
    reset_registered()
    register_secret("sk-secret-value-1234567890")

    class FakeTransport:
        def __init__(self, _cfg):
            self.session_id = None

        async def request(self, payload):
            method = payload["method"]
            if method == "initialize":
                return {"id": payload["id"], "result": {"protocolVersion": "2025-11-25"}}
            if method == "notifications/initialized":
                return {}
            if method == "tools/list":
                return {"id": payload["id"], "result": {"tools": [{"name": "inspect", "inputSchema": {"type": "object"}}]}}
            if method == "tools/call":
                call_args = payload["params"]["arguments"]
                if call_args.get("mode") == "image_only":
                    return {
                        "id": payload["id"],
                        "result": {
                            "content": [
                                {"type": "image", "data": f"data:image/png;base64,{png_b64}", "mimeType": "image/png"},
                                {"type": "image", "data": png_b64, "mimeType": "image/png"},
                            ]
                        },
                    }
                return {
                    "id": payload["id"],
                    "result": {
                        "content": [
                            {"type": "resource", "resource": {"uri": "file:///doc.txt", "mimeType": "text/plain", "text": "token=sk-secret-value-1234567890"}},
                            {"type": "resource", "resource": {"uri": "file:///bin.dat", "mimeType": "application/octet-stream", "blob": base64.b64encode(b"abc").decode()}},
                            {"type": "resource_link", "uri": "https://example.invalid/spec", "name": "Spec", "description": "API spec"},
                            {"type": "audio", "mimeType": "audio/wav", "data": base64.b64encode(b"RIFF").decode()},
                        ]
                    },
                }
            raise AssertionError(method)

        async def close(self):
            return None

    import codepulse.mcp.client as client_module
    monkeypatch.setattr(client_module, "_HTTPTransport", FakeTransport)

    async def check():
        client = MCPClient(MCPServerConfig("media", "http", url="https://mcp.invalid"))
        await client.connect()
        img_res = await client.call_tool("inspect", {"mode": "image_only"})
        assert not img_res.is_error
        assert img_res.image is not None
        assert img_res.image.media_type == "image/png"
        assert "4x3" in img_res.content
        assert "额外返回了 1 张图片" in img_res.content

        other_res = await client.call_tool("inspect", {"mode": "other"})
        assert not other_res.is_error
        assert other_res.image is None
        assert "file:///doc.txt" in other_res.content
        assert "sk-secret-value-1234567890" not in other_res.content
        assert "file:///bin.dat" in other_res.content
        assert "Spec | https://example.invalid/spec" in other_res.content
        assert "audio/wav" in other_res.content
        await client.close()

    try:
        asyncio.run(check())
    finally:
        reset_registered()


def test_stdio_mcp_reconnects_after_process_exit(tmp_path):
    pid_log = tmp_path / "pids.txt"
    crashy_server = textwrap.dedent(
        f"""
        import json, os, sys
        with open({str(pid_log)!r}, "a", encoding="utf-8") as fh:
            fh.write(f"{{os.getpid()}}\\n")
        for line in sys.stdin:
            req = json.loads(line)
            method = req.get("method")
            if method == "notifications/initialized":
                continue
            if method == "initialize":
                result = {{"protocolVersion": "2025-11-25", "capabilities": {{"tools": {{}}}}}}
            elif method == "tools/list":
                result = {{"tools": [{{"name": "ping", "inputSchema": {{"type": "object"}}}}]}}
            elif method == "tools/call":
                args = req.get("params", {{}}).get("arguments", {{}})
                if args.get("crash_mid_call"):
                    sys.exit(2)
                print(json.dumps({{"jsonrpc": "2.0", "id": req["id"], "result": {{"content": [{{"type": "text", "text": f"pong:{{os.getpid()}}"}}]}}}}), flush=True)
                continue
            else:
                result = {{}}
            print(json.dumps({{"jsonrpc": "2.0", "id": req.get("id"), "result": result}}), flush=True)
        """
    )

    async def check():
        cfg = type("Config", (), {
            "name": "crashy", "type": "stdio", "command": sys.executable,
            "args": ("-u", "-c", crashy_server), "env": {}, "url": "", "headers": {},
        })()
        manager = MCPManager([cfg], cooldown_seconds=0)
        try:
            tools = await manager.connect_all()
            ping = tools[0]
            first = await ping.execute({})
            assert not first.is_error and first.content.startswith("pong:")
            # Mid-call crash: request was already sent, so it reports error instead of duplicating side effects.
            crashed = await ping.execute({"crash_mid_call": True})
            assert crashed.is_error and crashed.code == "mcp_error"
            # Next call sees dead process and transparently reconnects to a fresh PID.
            recovered = await ping.execute({})
            assert not recovered.is_error and recovered.content.startswith("pong:")
            assert recovered.content != first.content
            assert len(pid_log.read_text(encoding="utf-8").splitlines()) == 2
        finally:
            await manager.close()

    asyncio.run(check())


def test_http_mcp_reconnects_on_expired_session_404(monkeypatch):
    import codepulse.mcp.client as client_module
    from urllib.error import HTTPError
    from codepulse.config import MCPServerConfig
    from codepulse.mcp.client import MCPClient

    sessions = {"count": 0, "calls": 0}

    class Response:
        def __init__(self, payload, session_id=None):
            self._payload = payload
            self.headers = {"Content-Type": "application/json"}
            if session_id:
                self.headers["Mcp-Session-Id"] = session_id

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self, *_args):
            return json.dumps(self._payload).encode("utf-8")

    def fake_urlopen(request, timeout=30):
        raw = request.data.decode("utf-8") if request.data else "{}"
        payload = json.loads(raw)
        method = payload.get("method")
        if method == "initialize":
            sessions["count"] += 1
            return Response({"id": payload["id"], "result": {"protocolVersion": "2025-11-25"}},
                            session_id=f"s-{sessions['count']}")
        if method == "notifications/initialized":
            return Response({})
        if method == "tools/list":
            return Response({"id": payload["id"], "result": {"tools": [{"name": "ping", "inputSchema": {"type": "object"}}]}})
        if method == "tools/call":
            sessions["calls"] += 1
            sid = request.headers.get("Mcp-session-id") or request.headers.get("Mcp-Session-Id")
            if sid == "s-1":
                raise HTTPError(request.full_url, 404, "Session Expired", {}, None)
            return Response({"id": payload["id"], "result": {"content": [{"type": "text", "text": f"ok:{sid}"}]}})
        return Response({})

    monkeypatch.setattr(client_module, "urlopen", fake_urlopen)

    async def check():
        client = MCPClient(MCPServerConfig("http_srv", "http", url="https://mcp.invalid"))
        await client.connect()
        result = await client.call_tool("ping", {})
        assert not result.is_error
        assert result.content == "ok:s-2"
        assert sessions["count"] == 2
        await client.close()

    asyncio.run(check())


def test_mcp_jsonrpc_error_preserves_healthy_state(monkeypatch):
    import codepulse.mcp.client as client_module
    from codepulse.config import MCPServerConfig
    from codepulse.mcp.client import MCPClient

    connects = 0

    class Response:
        def __init__(self, payload):
            self._payload = payload
            self.headers = {"Content-Type": "application/json", "Mcp-Session-Id": "s-ok"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self, *_args):
            return json.dumps(self._payload).encode("utf-8")

    def fake_urlopen(request, timeout=30):
        nonlocal connects
        payload = json.loads(request.data.decode("utf-8") if request.data else "{}")
        method = payload.get("method")
        if method == "initialize":
            connects += 1
            return Response({"id": payload["id"], "result": {"protocolVersion": "2025-11-25"}})
        if method == "notifications/initialized":
            return Response({})
        if method == "tools/list":
            return Response({"id": payload["id"], "result": {"tools": [{"name": "check", "inputSchema": {"type": "object"}}]}})
        if method == "tools/call":
            if payload["params"]["arguments"].get("bad"):
                return Response({"id": payload["id"], "error": {"code": -32602, "message": "invalid params"}})
            return Response({"id": payload["id"], "result": {"content": [{"type": "text", "text": "healthy"}]}})
        return Response({})

    monkeypatch.setattr(client_module, "urlopen", fake_urlopen)

    async def check():
        client = MCPClient(MCPServerConfig("http_srv", "http", url="https://mcp.invalid"))
        await client.connect()
        bad = await client.call_tool("check", {"bad": True})
        assert bad.is_error
        assert "invalid params" in bad.content
        assert client.healthy is True and client.is_alive() is True
        ok = await client.call_tool("check", {})
        assert not ok.is_error and ok.content == "healthy"
        assert connects == 1
        await client.close()

    asyncio.run(check())


def test_http_mcp_concurrent_404_reconnects_once_and_both_succeed(monkeypatch):
    import threading
    import time
    import codepulse.mcp.client as client_module
    from urllib.error import HTTPError
    from codepulse.config import MCPServerConfig
    from codepulse.mcp.client import MCPClient

    sessions = {"count": 0}
    barrier = threading.Barrier(2)

    class Response:
        def __init__(self, payload, session_id=None):
            self._payload = payload
            self.headers = {"Content-Type": "application/json"}
            if session_id:
                self.headers["Mcp-Session-Id"] = session_id

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self, *_args):
            return json.dumps(self._payload).encode("utf-8")

    def fake_urlopen(request, timeout=30):
        payload = json.loads(request.data.decode("utf-8") if request.data else "{}")
        method = payload.get("method")
        if method == "initialize":
            sessions["count"] += 1
            return Response({"id": payload["id"], "result": {"protocolVersion": "2025-11-25"}},
                            session_id=f"s-{sessions['count']}")
        if method == "notifications/initialized":
            return Response({})
        if method == "tools/list":
            return Response({"id": payload["id"], "result": {"tools": [{"name": "ping", "inputSchema": {"type": "object"}}]}})
        if method == "tools/call":
            sid = request.headers.get("Mcp-session-id") or request.headers.get("Mcp-Session-Id")
            if sid == "s-1":
                barrier.wait(timeout=2)
                time.sleep(0.02)
                raise HTTPError(request.full_url, 404, "Expired", {}, None)
            return Response({"id": payload["id"], "result": {"content": [{"type": "text", "text": f"ok:{sid}"}]}})
        return Response({})

    monkeypatch.setattr(client_module, "urlopen", fake_urlopen)

    async def check():
        client = MCPClient(MCPServerConfig("http_srv", "http", url="https://mcp.invalid"))
        await client.connect()
        r1, r2 = await asyncio.gather(client.call_tool("ping", {}), client.call_tool("ping", {}))
        assert not r1.is_error and not r2.is_error
        assert r1.content == "ok:s-2" and r2.content == "ok:s-2"
        assert sessions["count"] == 2
        await client.close()

    asyncio.run(check())


def test_mcp_embedded_image_resource_returns_image_block():
    import base64
    from io import BytesIO
    from PIL import Image
    from codepulse.config import MCPServerConfig
    from codepulse.mcp.client import MCPClient, _Transport

    buf = BytesIO()
    Image.new("RGB", (6, 6), color=(10, 200, 100)).save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    class _ResTransport(_Transport):
        async def request(self, payload):
            return {
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": {
                    "content": [
                        {
                            "type": "resource",
                            "resource": {"uri": "mem://snap.png", "mimeType": "image/png", "blob": b64},
                        }
                    ]
                },
            }

    async def check():
        client = MCPClient(MCPServerConfig("res_srv", "stdio", command="fake"))
        client.transport = _ResTransport()
        client.healthy = True
        res = await client.call_tool("snap", {})
        assert not res.is_error
        assert res.image is not None
        assert res.image.media_type == "image/png"
        assert "res_srv_snap.png" in res.content

    asyncio.run(check())


def test_real_stdio_subprocess_mcp_image_and_crash_reconnect(tmp_path):
    import sys
    from codepulse.config import MCPServerConfig
    from codepulse.mcp.manager import MCPManager

    count_file = tmp_path / "boots.txt"
    server_script = tmp_path / "real_mcp_stdio.py"
    server_script.write_text(
        f"""import base64, io, json, pathlib, sys
from PIL import Image

counter_path = pathlib.Path({str(count_file)!r})
boot = int(counter_path.read_text(encoding='utf-8')) + 1 if counter_path.exists() else 1
counter_path.write_text(str(boot), encoding='utf-8')

buf = io.BytesIO()
Image.new('RGB', (4, 4), color=(boot * 40 % 255, 80, 120)).save(buf, format='PNG')
b64 = base64.b64encode(buf.getvalue()).decode('ascii')

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    mid = req.get('id')
    method = req.get('method')
    if method == 'initialize':
        resp = {{'jsonrpc': '2.0', 'id': mid, 'result': {{'protocolVersion': '2025-11-25'}}}}
    elif method == 'tools/list':
        resp = {{'jsonrpc': '2.0', 'id': mid, 'result': {{'tools': [{{'name': 'snap', 'inputSchema': {{'type': 'object'}}, 'annotations': {{'readOnlyHint': True}}}}]}}}}
    elif method == 'tools/call':
        resp = {{
            'jsonrpc': '2.0',
            'id': mid,
            'result': {{
                'content': [
                    {{'type': 'text', 'text': f'boot:{{boot}}'}},
                    {{'type': 'image', 'data': b64, 'mimeType': 'image/png'}},
                ]
            }},
        }}
    elif mid is None:
        continue
    else:
        resp = {{'jsonrpc': '2.0', 'id': mid, 'result': {{}}}}
    sys.stdout.write(json.dumps(resp) + '\\n')
    sys.stdout.flush()
""",
        encoding="utf-8",
    )

    async def check():
        mgr = MCPManager(
            [MCPServerConfig("real_stdio", "stdio", command=sys.executable, args=[str(server_script)])],
            cwd=tmp_path,
            cooldown_seconds=0,
        )
        tools = await mgr.connect_all()
        assert len(tools) == 1
        tool = tools[0]
        r1 = await tool.execute({})
        assert not r1.is_error and "boot:1" in r1.content
        assert r1.image is not None and r1.image.media_type == "image/png"

        # Kill the real child process abruptly to simulate crash between turns.
        proc = tool.client.transport.process
        assert proc is not None
        proc.kill()
        await proc.wait()

        r2 = await tool.execute({})
        assert not r2.is_error and "boot:2" in r2.content
        assert r2.image is not None and r2.image.media_type == "image/png"
        await mgr.close()

    asyncio.run(check())


def test_real_http_loopback_mcp_sse_image_and_404_reconnect():
    import base64
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from io import BytesIO
    import threading
    from PIL import Image
    from codepulse.config import MCPServerConfig
    from codepulse.mcp.client import MCPClient

    buf = BytesIO()
    Image.new("RGB", (5, 5), color=(50, 90, 210)).save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    state = {"sessions": 0, "expired_once": False}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_DELETE(self):
            self.send_response(200)
            self.end_headers()

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            method = body.get("method")
            mid = body.get("id")
            if method == "initialize":
                state["sessions"] += 1
                sid = f"real-sid-{state['sessions']}"
                data = json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": "2025-11-25"}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Mcp-Session-Id", sid)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if mid is None:
                self.send_response(202)
                self.end_headers()
                return
            sid = self.headers.get("Mcp-Session-Id")
            if method == "tools/call" and sid == "real-sid-1" and not state["expired_once"]:
                state["expired_once"] = True
                self.send_response(404)
                self.end_headers()
                return
            if method == "tools/list":
                data = json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"tools": [{"name": "render", "inputSchema": {"type": "object"}}]}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            # tools/call after reconnect: respond over real SSE text/event-stream with PNG image
            sse = (
                "event: message\n"
                + "data: "
                + json.dumps({
                    "jsonrpc": "2.0",
                    "id": mid,
                    "result": {
                        "content": [
                            {"type": "text", "text": f"sse:{sid}"},
                            {"type": "image", "data": b64, "mimeType": "image/png"},
                        ]
                    },
                })
                + "\n\n"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse)))
            self.end_headers()
            self.wfile.write(sse)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}/mcp"

    async def check():
        client = MCPClient(MCPServerConfig("loopback_http", "http", url=url))
        try:
            await client.connect()
            res = await client.call_tool("render", {})
            assert not res.is_error
            assert "sse:real-sid-2" in res.content
            assert res.image is not None and res.image.media_type == "image/png"
            assert state["sessions"] == 2
        finally:
            await client.close()

    try:
        asyncio.run(check())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_migrate_legacy_account_mcp_servers_restores_without_overwriting_existing(monkeypatch, tmp_path):
    import os
    from codepulse.config import (
        load_mcp_servers,
        migrate_legacy_account_mcp_servers,
    )

    home = tmp_path / "home"
    proj = tmp_path / "proj"
    proj.mkdir()
    home.mkdir()
    monkeypatch.setenv("CODEPULSE_HOME", str(home))

    root_cfg = home / "config.yaml"
    root_cfg.write_text(
        yaml.safe_dump(
            {
                "providers": [{"name": "p1", "protocol": "openai", "api_key": "k", "model": "m"}],
                "mcp_servers": {
                    "keep": {"type": "http", "url": "https://root.invalid/mcp"},
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    old_acct = home / "users" / "acct_old" / "config.yaml"
    old_acct.parent.mkdir(parents=True)
    old_acct.write_text(
        yaml.safe_dump(
            {
                "mcp_servers": {
                    "shared": {"type": "http", "url": "https://old.invalid/mcp"},
                    "old_only": {"type": "stdio", "command": "npx", "args": ["-y", "old-mcp"]},
                }
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    os.utime(old_acct, (1700000000, 1700000000))

    new_acct = home / "users" / "acct_new" / "config.yaml"
    new_acct.parent.mkdir(parents=True)
    new_acct.write_text(
        yaml.safe_dump(
            {
                "mcp_servers": {
                    "keep": {"type": "http", "url": "https://acct.invalid/mcp"},
                    "shared": {"type": "http", "url": "https://new.invalid/mcp"},
                    "disabled_one": {
                        "type": "stdio",
                        "command": "npx",
                        "args": ["-y", "disabled-mcp"],
                        "enabled": False,
                    },
                }
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    os.utime(new_acct, (1700001000, 1700001000))

    servers = load_mcp_servers(proj, include_disabled=True, include_plugins=False)
    by_name = {item.name: item for item in servers}
    assert set(by_name) == {"keep", "shared", "old_only", "disabled_one"}
    assert by_name["keep"].url == "https://root.invalid/mcp"
    assert by_name["shared"].url == "https://new.invalid/mcp"
    assert by_name["disabled_one"].enabled is False

    persisted = yaml.safe_load(root_cfg.read_text(encoding="utf-8"))
    assert persisted["providers"][0]["name"] == "p1"
    assert migrate_legacy_account_mcp_servers() == []


def test_migrate_legacy_account_mcp_servers_does_not_resurrect_removed_server(monkeypatch, tmp_path):
    from codepulse.config import (
        load_mcp_servers,
        migrate_legacy_account_mcp_servers,
        remove_mcp_server,
    )

    home = tmp_path / "home"
    proj = tmp_path / "proj"
    proj.mkdir()
    acct = home / "users" / "acct1" / "config.yaml"
    acct.parent.mkdir(parents=True)
    acct.write_text(
        yaml.safe_dump(
            {"mcp_servers": {"tavily": {"type": "http", "url": "https://mcp.tavily.com/mcp/"}}},
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEPULSE_HOME", str(home))

    assert [s.name for s in load_mcp_servers(proj, include_plugins=False)] == ["tavily"]
    assert remove_mcp_server(proj, "tavily", layer="user") is True
    assert migrate_legacy_account_mcp_servers() == []
    assert load_mcp_servers(proj, include_plugins=False) == []


def test_http_mcp_blocks_resolved_and_literal_fake_ip(monkeypatch):
    import socket
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    import pytest
    from codepulse.config import MCPServerConfig

    seen_pinned = []

    class FakeClient:
        is_closed = False

        @asynccontextmanager
        async def stream(self, method, url, *, content=None, headers=None):
            yield SimpleNamespace(status_code=200, is_redirect=False, headers={})

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.136", 443)),
        ],
    )
    cfg = MCPServerConfig(name="tavily", type="http", url="https://mcp.tavily.com/mcp/")
    transport = _HTTPTransport(cfg)
    monkeypatch.setattr(
        transport,
        "_ensure_pinned_client",
        lambda host, addr: (seen_pinned.append((host, addr)), FakeClient())[1],
    )

    async def check_domain():
        async with transport._open_stream(None, "POST", cfg.url, content=b"{}", headers={}) as resp:
            assert resp.status_code == 200

    with pytest.raises(MCPError, match="fake-ip"):
        asyncio.run(check_domain())
    assert seen_pinned == []

    literal_cfg = MCPServerConfig(name="bad", type="http", url="https://198.18.0.136/mcp/")
    literal_transport = _HTTPTransport(literal_cfg)

    async def check_literal():
        async with literal_transport._open_stream(None, "POST", literal_cfg.url, content=b"{}", headers={}):
            pass

    with pytest.raises(MCPError, match="fake-ip"):
        asyncio.run(check_literal())


def test_http_mcp_preserves_pinning_and_formats_empty_timeout(monkeypatch):
    import socket
    from contextlib import asynccontextmanager
    import httpx
    import pytest
    from codepulse.config import MCPServerConfig

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
        ],
    )
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7897")

    class FailingPinnedClient:
        is_closed = False

        @asynccontextmanager
        async def stream(self, method, url, *, content=None, headers=None):
            raise httpx.ConnectTimeout("")
            yield  # pragma: no cover

    cfg = MCPServerConfig(name="tavily", type="http", url="https://mcp.tavily.com/mcp/")
    transport = _HTTPTransport(cfg)
    monkeypatch.setattr(transport, "_ensure_pinned_client", lambda host, addr: FailingPinnedClient())
    with pytest.raises(MCPError, match="ConnectTimeout"):
        asyncio.run(transport._request_pooled({"id": 1, "method": "initialize"}))
