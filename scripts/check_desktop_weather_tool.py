"""Real weather service through desktop registration and Agent, without model relay."""
import asyncio
import json
import tempfile
from pathlib import Path

from codepulse.agent import Agent
from codepulse.conversation import Conversation
from codepulse.desktop.settings.desktop_mcp import DesktopMCP
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from codepulse.permission import PermissionEngine
from codepulse.tool import new_default_registry

root = Path.cwd()

async def run():
    with tempfile.TemporaryDirectory(prefix="codepulse-weather-tool-qa-") as tmp:
        requests = []
        notices = []
        approvals = []
        async def approve(request):
            allowed = request.tool_name in {"weather", "mcp__weather__get_weather"}
            approvals.append({"tool": request.tool_name, "allowed": allowed})
            return "allow_once" if allowed else "deny"
        registry = new_default_registry(root)
        bridge = DesktopMCP(root, registry, approve, notices.append, trust_path=Path(tmp)/"trust.yaml")
        bridge.manager.servers = [server for server in bridge.manager.servers if server.name == "weather"]
        class Provider:
            name = model = "weather-service-qa"
            async def stream(self, request):
                requests.append(request)
                if len(requests) == 1:
                    assert "mcp__weather__get_weather" in {tool["name"] for tool in request.tools}
                    yield ToolCallComplete("weather-qa", "mcp__weather__get_weather", {"city": "玉林", "province": "广西"})
                    yield StreamEnd(stop_reason="tool_calls")
                else:
                    envelope = json.loads(request.messages[-1].tool_results[0].content)
                    assert not envelope["is_error"], envelope
                    payload = json.loads(envelope["content"])
                    assert payload["坐标"] == "22.65541,110.17819", payload
                    assert payload["当前天气"] and payload["气温"]
                    report = {"success": True, "tools": [tool.name for tool in bridge.manager.tools],
                              "weather": payload, "approvals": approvals, "notices": notices}
                    (root/".codepulse/ui-preview/weather-tool-live.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
                    yield TextDelta("真实天气服务查询成功")
                    yield StreamEnd()
        try:
            assert await bridge.connect()
            engine = PermissionEngine(root, user_dir=Path(tmp)/"user")
            agent = Agent(Provider(), registry, cwd=str(root), permission_engine=engine, permission_prompt=approve)
            conv = Conversation()
            conv.add_user("查询广西玉林天气")
            events = [event async for event in agent.run(conv)]
            assert not any(event.err for event in events), events
            assert conv.history[-1].content == "真实天气服务查询成功"
            print("PASS_REAL_WEATHER_THROUGH_DESKTOP_REGISTRY_AGENT_AND_PERMISSION", flush=True)
        finally:
            await bridge.close()
        assert all(client.transport.process is None for client in bridge.manager.clients.values())

asyncio.run(run())
