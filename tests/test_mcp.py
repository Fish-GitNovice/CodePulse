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
from codepulse.agent import Agent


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
        assert reloaded.check("mcp__fake__mutate", {"text": "任意参数"}).allowed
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
