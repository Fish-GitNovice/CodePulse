import asyncio
import json
import queue
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from codepulse.desktop import PROJECT_ROOT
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


def _projected_weather_payload(block):
    prefix = '<untrusted-data source="mcp__weather__get_weather" trust="data-only">\n'
    suffix = '\n</untrusted-data>'
    assert not block.is_error and block.content.startswith(prefix) and block.content.endswith(suffix)
    return json.loads(block.content[len(prefix):-len(suffix)])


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
                payload = _projected_weather_payload(result)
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
    stored = next(block for m in worker.conversation.history for block in m.tool_results
                  if block.tool_use_id == "weather-call")
    assert json.loads(stored.content)["city"] == "玉林"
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
    root = PROJECT_ROOT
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
    root = PROJECT_ROOT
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


def test_single_failed_mcp_does_not_prevent_reusing_healthy_servers(configured_project):
    from codepulse.session.resources import ConnectionPool

    config_path = configured_project / ".codepulse.yaml"
    data = yaml.safe_load(config_path.read_text())
    data["mcp_servers"]["broken"] = {"type": "stdio", "command": "codepulse-definitely-missing-server"}
    config_path.write_text(yaml.safe_dump(data))

    async def approve(_request):
        return "allow_always"

    async def check():
        pool = ConnectionPool()
        def candidate():
            return DesktopMCP(configured_project, new_default_registry(configured_project), approve, lambda _: None)

        first = candidate()
        async def connect_first():
            await first.connect()
            return first

        lease = await pool.acquire("mcp", first.connection_key(), connect_first, reusable=first.can_reuse)
        await pool.release([lease])
        assert "weather" in first.manager.clients and "broken" in first.manager.errors

        second = candidate()
        async def must_not_reconnect():
            raise AssertionError("Healthy MCP servers should still be reused when another server failed")

        reused = await pool.acquire("mcp", second.connection_key(), must_not_reconnect, reusable=second.can_reuse)
        second.reuse(reused.resource)
        assert second.registry.get("mcp__weather__get_weather") is not None

        # If no healthy client remains, reuse is declined so the next turn retries.
        weather_client = first.manager.clients.pop("weather")
        assert not candidate().can_reuse(first)
        first.manager.clients["weather"] = weather_client

        await pool.release([reused])
        await pool.close()

    asyncio.run(check())


def test_mcp_catalog_cache_enables_lazy_activation_without_spawning_on_connect(configured_project, monkeypatch):
    from codepulse.mcp import LazyMCPTool
    from codepulse.runtime_services import snapshot_mcp

    root = configured_project
    monkeypatch.setattr(manager_module, "_SERVER_COOLDOWNS", {})

    async def approve(_request):
        return "allow_always"

    async def check():
        warm = DesktopMCP(root, new_default_registry(root), approve, lambda _: None)
        connected = await warm.connect()
        assert [t.name for t in connected] == ["mcp__weather__get_weather"]
        assert "weather" in warm.manager.clients
        await warm.close()

        connect_calls: list[str] = []
        orig_connect_one = MCPManager.connect_one

        async def spy_connect_one(self, config, *args, **kwargs):
            connect_calls.append(config.name)
            return await orig_connect_one(self, config, *args, **kwargs)

        monkeypatch.setattr(MCPManager, "connect_one", spy_connect_one)

        lazy_bridge = DesktopMCP(root, new_default_registry(root), approve, lambda _: None)
        registered = await lazy_bridge.connect()
        try:
            assert [t.name for t in registered] == ["mcp__weather__get_weather"]
            assert lazy_bridge.manager.clients == {}
            assert set(lazy_bridge.manager.lazy_servers) == {"weather"}
            assert connect_calls == []
            assert isinstance(lazy_bridge.registry.get("mcp__weather__get_weather"), LazyMCPTool)

            snaps = snapshot_mcp(root, registry=lazy_bridge.registry)
            assert "weather" in snaps

            res = await lazy_bridge.registry.execute("mcp__weather__get_weather", {"city": "深圳"})
            assert not res.is_error
            payload = json.loads(res.content)
            assert payload["city"] == "深圳"
            assert connect_calls == ["weather"]
            assert "weather" in lazy_bridge.manager.clients
            assert "weather" not in lazy_bridge.manager.lazy_servers

            # Second call reuses live client without spawning again.
            res2 = await lazy_bridge.registry.execute("mcp__weather__get_weather", {"city": "南宁"})
            assert not res2.is_error
            assert json.loads(res2.content)["city"] == "南宁"
            assert connect_calls == ["weather"]
        finally:
            await lazy_bridge.close()

    asyncio.run(check())


def test_lazy_mcp_concurrent_calls_coalesce_single_connection(configured_project, monkeypatch):
    root = configured_project
    monkeypatch.setattr(manager_module, "_SERVER_COOLDOWNS", {})

    async def approve(_request):
        return "allow_always"

    async def check():
        warm = DesktopMCP(root, new_default_registry(root), approve, lambda _: None)
        await warm.connect()
        await warm.close()

        connect_calls: list[str] = []
        orig_connect_one = MCPManager.connect_one

        async def spy_connect_one(self, config, *args, **kwargs):
            connect_calls.append(config.name)
            return await orig_connect_one(self, config, *args, **kwargs)

        monkeypatch.setattr(MCPManager, "connect_one", spy_connect_one)

        bridge = DesktopMCP(root, new_default_registry(root), approve, lambda _: None)
        await bridge.connect()
        try:
            assert bridge.manager.clients == {}
            r1, r2 = await asyncio.gather(
                bridge.registry.execute("mcp__weather__get_weather", {"city": "北京"}),
                bridge.registry.execute("mcp__weather__get_weather", {"city": "上海"}),
            )
            assert not r1.is_error and not r2.is_error
            assert {json.loads(r1.content)["city"], json.loads(r2.content)["city"]} == {"北京", "上海"}
            assert connect_calls == ["weather"]
        finally:
            await bridge.close()

    asyncio.run(check())


def test_lazy_mcp_catalog_invalidated_when_server_config_changes(configured_project, monkeypatch):
    root = configured_project
    monkeypatch.setattr(manager_module, "_SERVER_COOLDOWNS", {})
    prompts = []

    async def approve(request):
        prompts.append(("approve", request))
        return "allow_always"

    async def check():
        warm = DesktopMCP(root, new_default_registry(root), approve, lambda _: None)
        assert [t.name for t in await warm.connect()] == ["mcp__weather__get_weather"]
        await warm.close()
        assert len(prompts) == 1

        # Lazy second connect reuses trust and catalog without prompting or connecting.
        lazy = DesktopMCP(root, new_default_registry(root), approve, lambda _: None)
        assert [t.name for t in await lazy.connect()] == ["mcp__weather__get_weather"]
        assert set(lazy.manager.lazy_servers) == {"weather"}
        assert len(prompts) == 1
        await lazy.close()

        # Modify server command args -> trust and cached catalog fingerprint are invalidated.
        config_path = root / ".codepulse.yaml"
        data = yaml.safe_load(config_path.read_text())
        data["mcp_servers"]["weather"]["args"] = ["-u", "server.py"]
        config_path.write_text(yaml.safe_dump(data))

        async def deny(request):
            prompts.append(("deny", request))
            return "deny"

        recheck = DesktopMCP(root, new_default_registry(root), deny, lambda _: None)
        assert await recheck.connect() == []
        assert recheck.manager.lazy_servers == {}
        assert len(prompts) == 2 and prompts[1][0] == "deny"
        await recheck.close()

    asyncio.run(check())


def test_mcp_cooldown_skips_auto_connect_but_allows_explicit_force_retry(configured_project, monkeypatch):
    from codepulse.config import MCPServerConfig
    from codepulse.mcp import MCPClient

    monkeypatch.setattr(manager_module, "_SERVER_COOLDOWNS", {})
    broken = MCPServerConfig(
        "broken",
        "stdio",
        command=sys.executable,
        args=("-c", "import sys; sys.exit(2)"),
    )
    spawn_attempts: list[str] = []
    orig_client_connect = MCPClient.connect

    async def spy_client_connect(self):
        spawn_attempts.append(self.config.name)
        return await orig_client_connect(self)

    monkeypatch.setattr(MCPClient, "connect", spy_client_connect)

    async def check():
        mgr1 = MCPManager([broken], cwd=configured_project, cooldown_seconds=120.0)
        await mgr1.connect_all()
        assert "broken" in mgr1.errors
        assert spawn_attempts == ["broken"]
        await mgr1.close()

        # Auto-connect / background ensure_connected skips cooled-down server without spawning.
        mgr2 = MCPManager([broken], cwd=configured_project, cooldown_seconds=120.0)
        await mgr2.connect_all()
        assert "broken" in mgr2.errors
        assert spawn_attempts == ["broken"]
        assert await mgr2.ensure_connected("broken", force=False) is None
        assert spawn_attempts == ["broken"]

        # Explicit user/tool-driven force=True bypasses cooldown and retries.
        assert await mgr2.ensure_connected("broken", force=True) is None
        assert spawn_attempts == ["broken", "broken"]
        await mgr2.close()

    asyncio.run(check())


def test_discover_tools_prewarms_lazy_mcp_server_in_background(configured_project, monkeypatch):
    from codepulse.mcp import LazyMCPTool

    root = configured_project
    monkeypatch.setattr(manager_module, "_SERVER_COOLDOWNS", {})
    monkeypatch.setenv("CODEPULSE_TOOL_LOADING", "adaptive")

    async def approve(_request):
        return "allow_always"

    async def pre_warm_cache():
        bridge = DesktopMCP(root, new_default_registry(root), approve, lambda _: None)
        await bridge.connect()
        await bridge.close()

    asyncio.run(pre_warm_cache())

    warm_calls: list[str] = []
    orig_ensure_warm = LazyMCPTool.ensure_warm

    async def spy_ensure_warm(self):
        warm_calls.append(self.config.name)
        await orig_ensure_warm(self)

    monkeypatch.setattr(LazyMCPTool, "ensure_warm", spy_ensure_warm)

    requests = []

    class Provider:
        name = model = "offline-test"

        async def stream(self, request):
            requests.append(request)
            if len(requests) == 1:
                assert "mcp__weather__get_weather" in request.system.environment
                assert warm_calls == []
                yield ToolCallComplete("discover-weather", "discover_tools", {"names": ["mcp__weather__get_weather"]})
                yield StreamEnd(stop_reason="tool_calls")
            elif len(requests) == 2:
                # Poll briefly while LLM turn 2 runs so background prewarm finishes naturally.
                for _ in range(40):
                    if warm_calls:
                        break
                    await asyncio.sleep(0.01)
                assert warm_calls == ["weather"]
                yield ToolCallComplete("weather-call", "mcp__weather__get_weather", {"city": "桂林"})
                yield StreamEnd(stop_reason="tool_calls")
            else:
                result = request.messages[-1].tool_results[0]
                assert _projected_weather_payload(result)["city"] == "桂林"
                yield TextDelta("懒加载预热完成")
                yield StreamEnd()

    monkeypatch.setattr(desktop_loop, "new_provider", lambda _cfg: Provider())
    monkeypatch.setattr(desktop_loop, "PermissionEngine", lambda cwd, **kw: PermissionEngine(cwd, user_dir=root / "test-home", **kw))
    worker = SimpleNamespace(
        project=root,
        providers=[SimpleNamespace(name="test", model="test")],
        provider_index=0,
        conversation=Conversation(),
        session_id="lazy-prewarm-test",
        messages=queue.Queue(),
        permission_mode="default",
        _ask_permission=approve,
    )
    worker.conversation.add_user("查下桂林天气")
    desktop_loop.TurnRunner._run_turn(worker)
    events = list(worker.messages.queue)
    assert not [item for item in events if item[0] == "error"]
    assert not [item for item in events if item[0] == "event" and item[1].err]
    assert warm_calls == ["weather"]
    assert worker.mcp_summary == [("weather", "就绪（按需启动） · 1 个工具")]


def test_mcp_server_rows_treats_ready_lazy_status_as_positive(tmp_path):
    (tmp_path / ".codepulse.yaml").write_text(
        yaml.safe_dump({"mcp_servers": {"rea": {"type": "stdio", "command": "npx", "args": ["-y", "rea-agents@6.5.0"]}}}),
        encoding="utf-8",
    )
    rows = desktop_mcp.mcp_server_rows(
        tmp_path,
        user_config=tmp_path / "user.yaml",
        trust_path=tmp_path / "trust.json",
        live=[("rea", "就绪（按需启动） · 5 个工具")],
    )
    row = next(r for r in rows if r["name"] == "rea")
    assert row["tone"] == "positive"
    assert row["status"] == "就绪（按需启动） · 5 个工具"


def test_mcp_persistent_cooldown_survives_restart_and_clears_on_force_success(configured_project, monkeypatch):
    from codepulse.config import MCPServerConfig
    from codepulse.mcp import MCPClient

    monkeypatch.setattr(manager_module, "_SERVER_COOLDOWNS", {})
    catalog_path = configured_project / "mcp_catalog.json"
    broken = MCPServerConfig("broken", "stdio", command=sys.executable, args=("-c", "import sys; sys.exit(2)"))
    spawn_attempts: list[str] = []
    orig_client_connect = MCPClient.connect

    async def spy_client_connect(self):
        spawn_attempts.append(self.config.name)
        return await orig_client_connect(self)

    monkeypatch.setattr(MCPClient, "connect", spy_client_connect)

    async def check():
        mgr1 = MCPManager([broken], cwd=configured_project, catalog_path=catalog_path, cooldown_seconds=120.0)
        await mgr1.connect_all()
        assert "broken" in mgr1.errors
        assert spawn_attempts == ["broken"]
        await mgr1.close()

        # Clear in-memory dict to simulate full process restart.
        monkeypatch.setattr(manager_module, "_SERVER_COOLDOWNS", {})
        mgr2 = MCPManager([broken], cwd=configured_project, catalog_path=catalog_path, cooldown_seconds=120.0)
        await mgr2.connect_all()
        assert "broken" in mgr2.errors
        assert spawn_attempts == ["broken"]

        # Explicit force=True bypasses persisted cooldown.
        assert await mgr2.ensure_connected("broken", force=True) is None
        assert spawn_attempts == ["broken", "broken"]
        await mgr2.close()

    asyncio.run(check())


def test_prewarm_mcp_catalog_warms_only_trusted_uncached_servers(configured_project):
    from codepulse.desktop.settings.desktop_mcp import prewarm_mcp_catalog
    from codepulse.mcp.trust import remember_trust, server_fingerprint

    trust_path = configured_project / "mcp_trust.yaml"
    catalog_path = configured_project / "mcp_catalog.json"

    # Untrusted project server must never be launched by background prewarm.
    assert prewarm_mcp_catalog(
        configured_project,
        trust_path=trust_path,
        catalog_path=catalog_path,
    ) == []

    # After trusting the project server, background prewarm populates the catalog cache.
    servers = load_mcp_servers(configured_project, user_config=configured_project / "absent_user.yaml")
    assert len(servers) == 1
    remember_trust(trust_path, str(configured_project.resolve()), servers[0].name, server_fingerprint(servers[0]))

    bridge_before = DesktopMCP(
        configured_project,
        new_default_registry(configured_project),
        lambda _: None,
        lambda _: None,
        trust_path=trust_path,
        catalog_path=catalog_path,
    )
    assert bridge_before.needs_live_connect() is True

    warmed = prewarm_mcp_catalog(
        configured_project,
        trust_path=trust_path,
        catalog_path=catalog_path,
    )
    assert warmed == ["weather"]

    # Once cached, DesktopMCP needs no live connect and a second prewarm is a no-op.
    bridge_after = DesktopMCP(
        configured_project,
        new_default_registry(configured_project),
        lambda _: None,
        lambda _: None,
        trust_path=trust_path,
        catalog_path=catalog_path,
    )
    assert bridge_after.needs_live_connect() is False
    assert prewarm_mcp_catalog(
        configured_project,
        trust_path=trust_path,
        catalog_path=catalog_path,
    ) == []

