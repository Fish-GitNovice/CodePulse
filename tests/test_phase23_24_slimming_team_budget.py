"""Phase 2.3 & 2.4 regression tests: lossless tool slimming, team/task schema & scope disambiguation, ContextBudgetPlanner."""
from __future__ import annotations

import asyncio
import json

from codepulse.agent import Agent
from codepulse.agent.tool_loading import CORE_TOOLS, _DEFERABLE, guided_tools
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, TextDelta
from codepulse.prompt.budget_planner import (
    REMINDER_MAX_TOKENS,
    bound_reminder_text,
    plan_request_budget,
)
from codepulse.team import TeamManager
from codepulse.team.tools import SendMessageTool, TaskGetTool, TaskListTool, TeamCreateTool, TaskUpdateTool
from codepulse.tool import new_default_registry
from codepulse.tool.base import Result


def test_lossless_tool_slimming_defers_vertical_and_low_freq_git_without_dropping_core():
    assert "apply_patch" in CORE_TOOLS
    assert {"git_push", "git_commit", "git_stage", "generate_image", "generate_video", "get_weather"} <= _DEFERABLE
    assert "git_status" not in _DEFERABLE
    assert "git_diff" not in _DEFERABLE
    assert "git_log" not in _DEFERABLE

    available = {"read", "edit", "apply_patch", "run", "git_status", "git_push", "generate_image", "get_weather"}
    selected = guided_tools("读取 memo.txt", available)
    assert selected is not None
    assert {"read", "edit", "apply_patch", "run", "git_status"} <= selected
    assert "git_push" not in selected
    assert "generate_image" not in selected
    assert "get_weather" not in selected


def test_team_tools_have_descriptions_enums_and_explicit_scope_disambiguation(tmp_path):
    mgr = TeamManager(tmp_path)
    mgr.create("alpha")

    for cls in (TeamCreateTool, TaskUpdateTool, TaskListTool, TaskGetTool, SendMessageTool):
        props = cls.parameters["properties"]
        assert all(isinstance(spec.get("description"), str) and spec["description"] for spec in props.values()), cls.name

    assert TeamCreateTool.parameters["properties"]["backend"]["enum"] == ["", "in-process", "tmux", "iterm2"]
    assert TaskUpdateTool.parameters["properties"]["status"]["enum"] == ["pending", "in_progress", "completed"]
    assert TaskListTool.parameters["properties"]["scope"]["enum"] == ["auto", "team", "subagent"]

    # Enum validation rejects invalid status/scope cleanly.
    bad_scope = asyncio.run(TaskListTool(mgr).execute({"scope": "invalid"}))
    assert bad_scope.is_error and bad_scope.code == "invalid_arguments"

    # Explicit scope='subagent' routes directly to fallback even when active_team is set!
    class _FallbackStub:
        async def execute(self, args):
            return Result(json.dumps({"from": "subagent_fallback", "args": args}))

    tl = TaskListTool(mgr, fallback=_FallbackStub())
    res_sub = asyncio.run(tl.execute({"scope": "subagent"}))
    assert not res_sub.is_error
    assert json.loads(res_sub.content)["from"] == "subagent_fallback"

    res_team = asyncio.run(tl.execute({"scope": "team", "team": "alpha"}))
    assert not res_team.is_error
    assert json.loads(res_team.content) == []


def test_context_budget_planner_caps_runaway_reminders_and_sheds_in_priority_order():
    huge_blocks = "\n".join(
        f"<system-reminder>\nBlock {i}: " + ("细节说明 " * 300) + "\n</system-reminder>"
        for i in range(12)
    )
    bounded, trimmed = bound_reminder_text(huge_blocks, max_tokens=REMINDER_MAX_TOKENS)
    assert trimmed is True
    assert bounded.count("<system-reminder>") == bounded.count("</system-reminder>")
    assert "Block 0" in bounded
    assert len(bounded) < len(huge_blocks)

    # Pressure scenario: total exceeds input_limit -> trims reminder + tool_directory + recommends compact.
    huge_dir = "\n".join(f"- mcp__srv__tool_{i:03d}: " + ("description " * 20) for i in range(120))
    plan = plan_request_budget(
        context_window=16_000,
        output_reserve=2_000,
        stable_system="S" * 6_000,
        tool_tokens=2_000,
        env_text="E" * 3_000,
        tool_directory=huge_dir,
        reminder_text=huge_blocks,
        history_tokens=9_000,
    )
    assert "reminder_cap" in plan.shed_actions
    assert "tool_directory_trim" in plan.shed_actions
    assert plan.recommend_compact is True
    assert len(plan.tool_directory) < len(huge_dir)
    assert set(plan.by_segment) == {
        "stable_system", "tools", "environment", "active_skills", "tool_directory", "reminder", "history",
    }


def test_agent_loop_records_budget_plan_in_trace(tmp_path):
    class SimpleProvider:
        name = model = "demo"
        capabilities = frozenset({"tool_use"})
        context_window = 128_000

        async def stream(self, request):
            yield TextDelta("ok")
            yield StreamEnd(stop_reason="stop")

    agent = Agent(SimpleProvider(), new_default_registry(tmp_path), permission_mode="bypassPermissions")
    conv = Conversation()
    conv.add_user("hi")

    async def _run():
        return [ev async for ev in agent.run(conv)]

    asyncio.run(_run())
    assert "budget_plan" in agent._trace.context
    bp = agent._trace.context["budget_plan"]
    assert bp["input_limit"] > 0 and bp["total_tokens"] > 0
