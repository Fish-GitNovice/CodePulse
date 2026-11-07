import asyncio
import json
import queue
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from codepulse.desktop.shell import desktop_loop
from codepulse.desktop.settings import desktop_mcp
from codepulse.config import load_mcp_servers
from codepulse.conversation import Conversation
from codepulse.desktop.settings.desktop_mcp import DesktopMCP, is_bundled_server
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from codepulse.mcp import MCPManager
from codepulse.mcp import manager as manager_module
from codepulse.mcp.trust import load_trust
from codepulse.permission import PermissionEngine
from codepulse.tool import new_default_registry


def test_project_mcp_reuses_process_and_rechecks_revoked_trust(configured_project):
    from codepulse.session.resources import ConnectionPool
    root = configured_project
    approvals = []
    async def approve(request):
        approvals.append(request)
        return 'allow_always'
    async def check():
        pool = ConnectionPool()
        def candidate():
            return DesktopMCP(root, new_default_registry(root), approve, lambda _: None)
        first = candidate()
        async def connect_first():
            await first.connect()
            return first
        lease = await pool.acquire('mcp', first.connection_key(), connect_first, reusable=first.can_reuse)
        await pool.release([lease])
        second = candidate()
        async def must_not_connect():
            raise AssertionError('Trusted live MCP connection should be reused')
        reused = await pool.acquire('mcp', second.connection_key(), must_not_connect, reusable=second.can_reuse)
        second.reuse(reused.resource)
        assert second.manager is first.manager
        assert second.registry.get('mcp__weather__get_weather') is not None
        assert len(approvals) == 1
        # A broken transport and a revoked trust record both prevent reuse.
        client = first.manager.clients['weather']
        client.healthy = False
        assert not candidate().can_reuse(first)
        client.healthy = True
        from codepulse.mcp import trust
        trust.DEFAULT_TRUST_PATH.write_text('{}', encoding='utf-8')
        assert not candidate().can_reuse(first)
        await pool.release([reused])
        await pool.close()
        assert client.transport.process is None
    asyncio.run(check())


@pytest.fixture
def configured_project(tmp_path, monkeypatch):
    # A real stdio server with a relative script path catches missing cwd.
    (tmp_path / "server.py").write_text('''
import json, os, sys
sys.stdin.reconfigure(encoding="utf-8")
sys.stdout.reconfigure(encoding="utf-8")
for line in sys.stdin:
    req = json.loads(line)
    method = req.get("method")
    if "id" not in req:
        continue
    if method == "tools/list":
        result = {"tools": [{"name": "get_weather", "description": "test weather", "inputSchema": {"type": "object", "properties": {"city": {"type": "string"}}}, "annotations": {"readOnlyHint": True}}]}
    elif method == "tools/call":
        result = {"content": [{"type": "text", "text": json.dumps({"city": req["params"]["arguments"]["city"], "cwd": os.getcwd()})}]}
    else:
        result = {}
    print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}), flush=True)
''', encoding="utf-8")
    data = {"mcp_servers": {"weather": {"type": "stdio", "command": sys.executable, "args": ["server.py"]}}}
    (tmp_path / ".codepulse.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setattr(desktop_mcp, "load_mcp_servers", lambda root: load_mcp_servers(root, user_config=tmp_path / "absent.yaml"))
    from codepulse.mcp import trust
    monkeypatch.setattr(trust, "DEFAULT_TRUST_PATH", tmp_path / "trust.yaml")
    return tmp_path


@pytest.mark.parametrize('tool_loading', ['full', 'adaptive'])
def test_desktop_worker_exposes_mcp_calls_with_permissions_and_saves(configured_project, monkeypatch, tool_loading):
    monkeypatch.setenv('CODEPULSE_TOOL_LOADING', tool_loading)
    root = configured_project
    approvals, requests = [], []

    async def approve(request):
        approvals.append(request)
        return "allow_once"

    class Provider:
        name = model = "offline-test"

        async def stream(self, request):
            requests.append(request)
            if tool_loading == 'adaptive' and len(requests) == 1:
                assert 'mcp__weather__get_weather' in request.system.environment
                assert 'discover_tools' in {item['name'] for item in request.tools}
                yield ToolCallComplete('discover-weather', 'discover_tools', {'names': ['mcp__weather__get_weather']})
                yield StreamEnd(stop_reason='tool_calls')
            elif len(requests) == (2 if tool_loading == 'adaptive' else 1):
                assert "mcp__weather__get_weather" in {item["name"] for item in request.tools}
                yield ToolCallComplete("weather-call", "mcp__weather__get_weather", {"city": "玉林"})
                yield StreamEnd(stop_reason="tool_calls")
            else:
                result = request.messages[-1].tool_results[0]
                assert not result.is_error
                # 成功结果直接是 MCP 工具自己的负载（无 JSON 包装）
                payload = json.loads(result.content)
                assert payload["city"] == "玉林"
                assert Path(payload["cwd"]) == root
                yield TextDelta("天气工具已返回数据")
                yield StreamEnd()

    monkeypatch.setattr(desktop_loop, "new_provider", lambda cfg: Provider())
    monkeypatch.setattr(desktop_loop, "PermissionEngine", lambda cwd, **kw: PermissionEngine(cwd, user_dir=root / "test-home", **kw))
    worker = SimpleNamespace(project=root, providers=[SimpleNamespace(name="test", model="test")],
                             provider_index=0, conversation=Conversation(), session_id="weather-test",
                             messages=queue.Queue(), permission_mode="default", _ask_permission=approve)
    worker.conversation.add_user("玉林天气")
    desktop_loop.TurnRunner._run_turn(worker)
    events = list(worker.messages.queue)
    assert not [item for item in events if item[0] == "error"]
    assert not [item for item in events if item[0] == "event" and item[1].err]
    assert len(approvals) == 2
    assert approvals[0].category == "mcp_server"
    assert approvals[1].tool_name == "mcp__weather__get_weather"
    assert worker.conversation.history[-1].content == "天气工具已返回数据"
    assert events[-1] == ("finished",) and worker.loop is None
    assert not load_trust()  # A one-time connection must not persist trust.


def test_server_denial_does_not_launch_or_remember(configured_project):
    async def check():
        registry = new_default_registry(configured_project)
        notices = []
        async def deny(request):
            return "deny"
        bridge = DesktopMCP(configured_project, registry, deny, notices.append)
        assert await bridge.connect() == []
        assert not bridge.manager.clients
        assert not registry.get("mcp__weather__get_weather")
        assert not load_trust()
        assert notices and "未允许连接 weather" in notices[0]
        await bridge.close()
    asyncio.run(check())


def test_session_connection_trust_is_volatile_and_requires_exact_config(configured_project):
    async def check():
        grants, requests = set(), []
        async def approve(request):
            requests.append(request)
            return 'allow_session'
        def candidate(session_grants):
            return DesktopMCP(configured_project, new_default_registry(configured_project), approve,
                              lambda _: None, session_grants=session_grants)
        first = candidate(grants)
        try:
            assert await first.connect()
            assert grants and not load_trust()
            assert candidate(grants).can_reuse(first)
            assert not candidate(set()).can_reuse(first)
            second = candidate(grants)
            try:
                assert await second.connect()
                assert len(requests) == 1
            finally:
                await second.close()
            path = configured_project / '.codepulse.yaml'
            config = yaml.safe_load(path.read_text())
            config['mcp_servers']['weather']['args'] = ['-u', 'server.py']
            path.write_text(yaml.safe_dump(config))
            changed = candidate(grants)
            assert not changed.can_reuse(first)
            try:
                assert await changed.connect()
                assert len(requests) == 2
                assert not load_trust()
            finally:
                await changed.close()
        finally:
            await first.close()
    asyncio.run(check())


def test_only_exact_app_bundled_servers_skip_connection_prompt(tmp_path):
    from codepulse.config import MCPServerConfig
    root = Path(desktop_mcp.__file__).resolve().parents[2]
    weather = MCPServerConfig("weather", "stdio", command=".venv/Scripts/python.exe",
                              args=("mcp_servers/weather_server.py",))
    fetch = MCPServerConfig("fetch", "stdio", command=".venv/Scripts/python.exe",
                            args=("-m", "mcp_server_fetch"))
    assert is_bundled_server(root, weather)
    assert is_bundled_server(root, fetch)
    assert not is_bundled_server(tmp_path, weather)
    assert not is_bundled_server(root, MCPServerConfig("weather", "stdio", command=weather.command,
                                                       args=("other.py",)))
    assert not is_bundled_server(root, MCPServerConfig("weather", "stdio", command=weather.command,
                                                       args=weather.args, env={"TOKEN": "x"}))


def test_bundled_weather_connects_without_prompt(monkeypatch):
    from codepulse.config import MCPServerConfig
    root = Path(desktop_mcp.__file__).resolve().parents[2]
    weather = MCPServerConfig("weather", "stdio", command=".venv/Scripts/python.exe",
                              args=("mcp_servers/weather_server.py",))
    monkeypatch.setattr(desktop_mcp, "load_mcp_servers", lambda _root: [weather])
    monkeypatch.setattr(desktop_mcp, "project_mcp_server_names", lambda _root: {"weather"})
    async def connect_all(self):
        return []
    monkeypatch.setattr(MCPManager, "connect_all", connect_all)
    async def check():
        async def reject_prompt(_request):
            raise AssertionError("built-in weather must not prompt")
        bridge = DesktopMCP(root, new_default_registry(root), reject_prompt, lambda _notice: None)
        assert await bridge.connect() == []
        assert [config.name for config in bridge.manager.servers] == ["weather"]
        await bridge.close()
    asyncio.run(check())


def test_trust_reused_but_changed_command_requires_new_confirmation(configured_project):
    async def check():
        decisions = []
        async def approve(request):
            decisions.append(request)
            return "allow_always"
        for _ in range(2):
            bridge = DesktopMCP(configured_project, new_default_registry(configured_project), approve, lambda _: None)
            try:
                assert await bridge.connect()
            finally:
                await bridge.close()
        assert len(decisions) == 1
        config_path = configured_project / ".codepulse.yaml"
        data = yaml.safe_load(config_path.read_text())
        data["mcp_servers"]["weather"]["args"] = ["-u", "server.py"]
        config_path.write_text(yaml.safe_dump(data))
        async def deny(request):
            decisions.append(request)
            return "deny"
        bridge = DesktopMCP(configured_project, new_default_registry(configured_project), deny, lambda _: None)
        assert await bridge.connect() == []
        assert len(decisions) == 2
        await bridge.close()
    asyncio.run(check())


def test_failed_service_notices_are_visible_and_other_tools_survive(configured_project):
    config_path = configured_project / ".codepulse.yaml"
    data = yaml.safe_load(config_path.read_text())
    data["mcp_servers"]["broken"] = {"type": "stdio", "command": "codepulse-definitely-missing-server"}
    config_path.write_text(yaml.safe_dump(data))
    async def check():
        notices = []
        async def approve(request):
            return "allow_once"
        registry = new_default_registry(configured_project)
        bridge = DesktopMCP(configured_project, registry, approve, notices.append)
        try:
            assert await bridge.connect()
            assert registry.get("mcp__weather__get_weather")
            assert any("broken 连接失败" in notice for notice in notices)
        finally:
            await bridge.close()
        assert all(client.transport.process is None for client in bridge.manager.clients.values())
    asyncio.run(check())


def test_cancel_during_server_initialize_closes_subprocess(configured_project, monkeypatch):
    (configured_project / "server.py").write_text("import sys\nfor line in sys.stdin:\n    pass\n")
    created = []
    original = manager_module.MCPClient
    class TrackingClient(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created.append(self)
    monkeypatch.setattr(manager_module, "MCPClient", TrackingClient)
    async def check():
        manager = MCPManager(load_mcp_servers(configured_project, user_config=configured_project / "absent.yaml"), cwd=configured_project)
        task = asyncio.create_task(manager.connect_all())
        async with asyncio.timeout(5):
            while not created or not created[0].transport or not created[0].transport.process:
                await asyncio.sleep(.01)
        process = created[0].transport.process
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert process.returncode is not None
        assert not manager.clients
        await manager.close()
    asyncio.run(check())
