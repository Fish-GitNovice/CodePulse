"""TUI 内 /mcp add|remove|list 的端到端测试。"""
import asyncio
import sys
import textwrap

import yaml

from codepulse.command import parse
from codepulse.config import ProviderConfig, load_mcp_servers, remove_mcp_server, upsert_mcp_server
from codepulse.llm import StreamEnd, TextDelta
from codepulse.mcp import MCPManager
from codepulse.tool import new_default_registry
from codepulse.tui.app import InputArea, CodePulseApp
from codepulse.tui.commands import new_command_registry


def fake_server_script() -> str:
    """最小 stdio MCP server：echo（只读）+ mutate（需确认）。"""
    return textwrap.dedent(
        """
        import json, sys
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
                text = req.get('params', {}).get('arguments', {}).get('text', 'ok')
                result = {'content': [{'type': 'text', 'text': text}]}
            else:
                result = {}
            print(json.dumps({'jsonrpc': '2.0', 'id': req.get('id'), 'result': result}), flush=True)
        """
    )


def test_upsert_and_remove_preserve_other_config_keys(tmp_path):
    target = tmp_path / ".codepulse.yaml"
    target.write_text(
        "providers:\n- name: demo\n  other: keep\nmcp_servers:\n  old:\n    type: http\n    url: https://old.invalid\n",
        encoding="utf-8",
    )
    upsert_mcp_server(tmp_path, "new", {"type": "stdio", "command": "npx", "args": ["-y", "@x/y"]})
    data = yaml.safe_load(target.read_text(encoding="utf-8"))
    assert data["providers"][0]["other"] == "keep"
    assert set(data["mcp_servers"]) == {"old", "new"}
    assert remove_mcp_server(tmp_path, "old") is True
    data = yaml.safe_load(target.read_text(encoding="utf-8"))
    assert set(data["mcp_servers"]) == {"new"}
    assert remove_mcp_server(tmp_path, "old") is False


def test_upsert_rejects_invalid_name_type_and_broken_yaml(tmp_path):
    for name in ("bad name", "a/b", "", "x" * 101):
        try:
            upsert_mcp_server(tmp_path, name, {"type": "stdio", "command": "x"})
            raised = False
        except ValueError:
            raised = True
        assert raised, name
    try:
        upsert_mcp_server(tmp_path, "ok", {"type": "stdio"})
        raised = False
    except ValueError:
        raised = True
    assert raised, "stdio 缺 command 应被拒绝"
    (tmp_path / ".codepulse.yaml").write_text("rules: [broken", encoding="utf-8")
    try:
        upsert_mcp_server(tmp_path, "ok", {"type": "stdio", "command": "x"})
        raised = False
    except ValueError:
        raised = True
    assert raised, "无法解析的旧文件应报错而不是覆盖"


def test_mcp_command_accepts_arguments():
    """带参命令的判定来自 registry 的 accepts_arguments（normalize_command 已删除）。"""
    assert parse("/mcp add x y") == ("mcp", "add x y", True)
    assert parse("/mcp") == ("mcp", "", True)
    command = new_command_registry().lookup("mcp")
    assert command is not None and command.accepts_arguments


def _make_app(monkeypatch, tmp_path):
    from codepulse.tui.app import new_provider

    class OfflineProvider:
        name = model = "offline"
        context_window = 200_000

        async def stream(self, conversation, system="", tools=None):
            yield TextDelta("ready")
            yield StreamEnd()

    provider = OfflineProvider()
    monkeypatch.setattr("codepulse.tui.app.new_provider", lambda config: provider)
    return CodePulseApp(
        [ProviderConfig("offline", "openai", "unused", "offline")],
        new_default_registry(tmp_path),
        preferences_path=str(tmp_path / ".codepulse" / "settings.yaml"),
        mcp_servers=load_mcp_servers(tmp_path),
    )


def test_mcp_add_connects_without_restart(monkeypatch, tmp_path):
    async def check():
        server_file = tmp_path / "fake_server.py"
        server_file.write_text(fake_server_script(), encoding="utf-8")
        app = _make_app(monkeypatch, tmp_path)
        async with app.run_test(size=(124, 30)) as pilot:
            await pilot.pause()
            app.query_one("#input", InputArea).load_text(f"/mcp add fakesrv {sys.executable} -u {server_file}")
            await pilot.press("enter")
            for _ in range(150):
                if app.mcp_manager is not None and "fakesrv" in app.mcp_manager.clients:
                    break
                await asyncio.sleep(0.1)
            await pilot.pause()
            assert "fakesrv" in app.mcp_manager.clients
            server_process = app.mcp_manager.clients["fakesrv"].transport.process
            names = {tool.name for tool in app.mcp_manager.tools}
            assert {"mcp__fakesrv__echo", "mcp__fakesrv__mutate"} <= names
            assert app.registry.get("mcp__fakesrv__echo") is not None
            assert app.permission_engine.check("mcp__fakesrv__echo", {}).code == "mcp_confirmation"
            assert app.permission_engine.check("mcp__fakesrv__mutate", {}).effect == "ask"
            data = yaml.safe_load((tmp_path / ".codepulse.yaml").read_text(encoding="utf-8"))
            assert data["mcp_servers"]["fakesrv"]["command"] == sys.executable
            # 重启等价验证：全新 manager 加载同一份配置也能连上
            manager = MCPManager(load_mcp_servers(tmp_path))
            tools = await manager.connect_all()
            assert {tool.name for tool in tools} >= {"mcp__fakesrv__echo", "mcp__fakesrv__mutate"}
            await manager.close()
        assert server_process.returncode is not None

    asyncio.run(check())


def test_mcp_remove_disables_tools_and_cleans_config(monkeypatch, tmp_path):
    async def check():
        server_file = tmp_path / "fake_server.py"
        server_file.write_text(fake_server_script(), encoding="utf-8")
        app = _make_app(monkeypatch, tmp_path)
        async with app.run_test(size=(124, 30)) as pilot:
            await pilot.pause()
            app.query_one("#input", InputArea).load_text(f"/mcp add fakesrv {sys.executable} -u {server_file}")
            await pilot.press("enter")
            for _ in range(150):
                if app.mcp_manager is not None and "fakesrv" in app.mcp_manager.clients:
                    break
                await asyncio.sleep(0.1)
            await pilot.pause()
            app.query_one("#input", InputArea).load_text("/mcp remove fakesrv")
            await pilot.press("enter")
            for _ in range(100):
                if app.mcp_manager is None or "fakesrv" not in app.mcp_manager.clients:
                    break
                await asyncio.sleep(0.1)
            await pilot.pause()
            assert app.registry.get("mcp__fakesrv__echo") is None  # disable 后对外不可见
            assert app.registry.get("mcp__fakesrv__mutate") is None
            data = yaml.safe_load((tmp_path / ".codepulse.yaml").read_text(encoding="utf-8"))
            assert "fakesrv" not in data.get("mcp_servers", {})

    asyncio.run(check())


def test_project_mcp_trust_prompt_renders_instead_of_blank_screen(monkeypatch, tmp_path):
    """项目级 MCP 的信任确认屏必须真的画出来，且不能堵住首帧。

    回归点：确认屏要等用户点击，而点击要等消息泵把屏幕挂载出来。若在 on_mount 里
    await 这个结果，消息泵就停转——弹屏挂不上、首帧也画不出，用户看到的是一块全黑
    的终端窗口（无报错、无输出、进程还活着）。
    """
    monkeypatch.setattr("codepulse.tui.app.MCP_TRUST_PATH", tmp_path / "mcp_trust.yaml")

    async def check():
        server_file = tmp_path / "fake_server.py"
        server_file.write_text(fake_server_script(), encoding="utf-8")
        (tmp_path / ".codepulse.yaml").write_text(
            yaml.safe_dump(
                {"mcp_servers": {"fakesrv": {"type": "stdio", "command": sys.executable, "args": ["-u", str(server_file)]}}}
            ),
            encoding="utf-8",
        )
        app = _make_app(monkeypatch, tmp_path)
        async with app.run_test(size=(124, 30)) as pilot:
            await pilot.pause()
            for _ in range(100):
                if "ConfirmScreen" in [type(screen).__name__ for screen in app.screen_stack]:
                    break
                await asyncio.sleep(0.1)
            # 弹窗挂上了，说明消息泵没被堵住
            assert [type(screen).__name__ for screen in app.screen_stack] == ["Screen", "ConfirmScreen"]
            # 首帧真的画出来了（黑屏时这里什么都没有）
            assert "CodePulse" in app.export_screenshot()
            # 拒绝后回到主屏，且不会去启动子进程
            await pilot.press("escape")
            for _ in range(100):
                if "ConfirmScreen" not in [type(screen).__name__ for screen in app.screen_stack]:
                    break
                await asyncio.sleep(0.1)
            assert [type(screen).__name__ for screen in app.screen_stack] == ["Screen"]
            assert not app.mcp_manager.clients

    asyncio.run(asyncio.wait_for(check(), 60))
