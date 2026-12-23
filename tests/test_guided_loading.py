"""Regression coverage for desktop guided disclosure."""

import asyncio
from types import SimpleNamespace

import pytest

from codepulse.agent import Agent
from codepulse.agent.tool_loading import guided_tools
from codepulse.conversation import Conversation
from codepulse.desktop.shell.desktop_loop import _desktop_tool_loading
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from codepulse.permission import PermissionEngine
from codepulse.tool import new_default_registry


@pytest.mark.parametrize(
    "goal, expected",
    [
        ("查明天气温", {"get_weather"}),
        ("读取 memo.txt，查一下杭州有没有下雨", {"get_weather"}),
        ("open https://example.org", {"web_fetch"}),
        ("联网核对新闻", {"web_fetch", "web_search"}),
        ("不用工具，算一下", set()),
        ("读取 report.csv", set()),
    ],
)
def test_guidance_preserves_extensions_and_core(goal, expected):
    base = {"read", "run", "mcp__search", "custom"}
    available = base | {"web_search", "web_fetch", "get_weather", "Agent", "deliver"}
    assert guided_tools(goal, available) == base | expected


@pytest.mark.parametrize(
    "goal",
    [
        "",
        "检查这个项目",
        "让团队查天气",
        "并行搜索 https://example.org",
        "读取 memo.txt 并交付文件",
        "x" * 513 + "天气",
        "use MCP to check weather",
    ],
)
def test_unclear_or_collaborative_work_keeps_full(goal):
    assert guided_tools(goal, {"read", "get_weather", "web_fetch"}) is None


def test_desktop_policy_preserves_overrides_and_limits(monkeypatch):
    registry = SimpleNamespace(definitions=lambda: [{"name": "TeamCreate"}, {"name": "Agent"}])
    provider = SimpleNamespace(context_window=128000)
    monkeypatch.delenv("CODEPULSE_TOOL_LOADING", raising=False)
    assert _desktop_tool_loading(registry, provider) == "guided"
    for window in (32000, 0):
        assert _desktop_tool_loading(registry, SimpleNamespace(context_window=window)) == "adaptive"
    for explicit in ("full", "adaptive", "guided"):
        monkeypatch.setenv("CODEPULSE_TOOL_LOADING", explicit)
        assert _desktop_tool_loading(registry, provider) == explicit


class Replay:
    name = model = "offline"
    context_window = 128000
    capabilities = frozenset({"tool_use"})

    def __init__(self, discover=False):
        self.requests = []
        self.discover = discover

    async def stream(self, request):
        self.requests.append({item["name"] for item in request.tools})
        if len(self.requests) == 1 and self.discover:
            yield ToolCallComplete("one", "discover_tools", {"names": ["web_fetch"]})
            yield StreamEnd(stop_reason="tool_calls")
        else:
            yield TextDelta("完成。")
            yield StreamEnd()


def run_trial(tmp_path, goal, discover=False, **kwargs):
    provider = Replay(discover)
    agent = Agent(
        provider,
        new_default_registry(tmp_path),
        tool_loading="guided",
        permission_engine=PermissionEngine(tmp_path, user_dir=tmp_path / "empty"),
        **kwargs,
    )
    conv = Conversation()
    conv.add_user(goal)

    async def run():
        async for event in agent.run(conv):
            assert event.err is None

    asyncio.run(run())
    return provider.requests


def test_unexpected_tool_can_still_be_loaded(tmp_path):
    first, second = run_trial(tmp_path, "查杭州天气", True)
    assert {"discover_tools", "get_weather", "read"} <= first
    assert "web_fetch" not in first and "web_fetch" in second


def test_filtered_hint_falls_back_only_to_authorized_tools(tmp_path):
    (first,) = run_trial(tmp_path, "查杭州天气", denied_tools=["get_weather", "run"])
    assert not {"get_weather", "run", "discover_tools"} & first
    assert "web_search" in first


def test_discovery_disabled_preserves_full_authorized_set(tmp_path):
    (first,) = run_trial(tmp_path, "查杭州天气", tool_filter=lambda name: name not in {"discover_tools", "web_fetch"})
    assert "web_search" in first and "get_weather" in first
    assert "web_fetch" not in first and "discover_tools" not in first


def test_explicit_team_tool_keeps_full_set():
    assert guided_tools("查杭州天气，再用 TaskList 列出任务", {"get_weather", "TaskList"}) is None


def test_guidance_resets_across_turns_and_steering(tmp_path):
    from codepulse.agent import PlanMode

    agent = Agent(
        Replay(),
        new_default_registry(tmp_path),
        tool_loading="guided",
        permission_engine=PermissionEngine(tmp_path, user_dir=tmp_path / "empty"),
    )
    conv = Conversation()

    def names():
        return {item["name"] for item in agent._select_iteration_tools(PlanMode.NORMAL)[1]}

    conv.add_user("查杭州天气")
    agent._reset_turn_state(conv)
    assert "web_fetch" not in names()
    agent._task_updates.append("再检查其他资料")
    assert "web_fetch" in names()
    conv.add_assistant("完成。")
    conv.add_user("读取 memo.txt")
    agent._reset_turn_state(conv)
    assert not {"get_weather", "web_fetch"} & names()
    assert "discover_tools" in names()
