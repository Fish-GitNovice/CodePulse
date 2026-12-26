"""Phase 1B regression tests: prompt cache stability, instruction budgets, image latch, guard waterfall, plan permission dedup."""
from __future__ import annotations

import asyncio
from pathlib import Path

from codepulse.agent import Agent, PlanMode
from codepulse.compact.layer1 import offload_and_snip
from codepulse.compact.state import new_session_runtime
from codepulse.conversation import Conversation
from codepulse.desktop.shell.desktop_loop import TurnRunner
from codepulse.llm import ImageBlock, Message, StreamEnd, TextDelta, ToolCallComplete, ToolResultBlock, ToolUseBlock
from codepulse.permission import PermissionEngine
from codepulse.prompt import build_system_prompt
from codepulse.prompt.budget import INSTRUCTION_BYTES, USER_INSTRUCTION_BYTES
from codepulse.tool import new_default_registry


class _TeamStub:
    def __init__(self, name: str) -> None:
        self._name = name

    def snapshot(self) -> dict[str, str]:
        return {"name": self._name, "status": "active"}


class _TeamManagerStub:
    def __init__(self, teams: list[_TeamStub]) -> None:
        self._teams = teams

    def list(self) -> list[_TeamStub]:
        return list(self._teams)


class _HostStub(TurnRunner):
    def __init__(self, project: Path, *, instructions: str, custom: str, teams: list[_TeamStub]) -> None:
        self.project = project
        self.instruction_text = instructions
        self.custom_instructions = custom
        self.memory_manager = None
        self.skills_catalog = None
        self.capability_mode = "thorough"
        self.team_manager = _TeamManagerStub(teams)


def test_current_teams_stays_out_of_stable_system_prompt_and_flows_to_dynamic_env(tmp_path):
    host_a = _HostStub(tmp_path, instructions="proj-rule", custom="user-rule", teams=[_TeamStub("alpha")])
    host_b = _HostStub(tmp_path, instructions="proj-rule", custom="user-rule", teams=[_TeamStub("alpha"), _TeamStub("beta")])

    stable_a = host_a._agent_system_prompt(None)
    stable_b = host_b._agent_system_prompt(None)

    assert stable_a == stable_b
    assert "Current teams:" not in stable_a
    assert "Current teams:" in host_a._dynamic_team_context()
    assert "beta" in host_b._dynamic_team_context()

    # Verify Agent appends dynamic_context_fn output to system.environment (not system.stable).
    captured = []

    class FakeProvider:
        name = model = "demo"
        capabilities = frozenset({"tool_use"})
        context_window = 128_000

        async def stream(self, request):
            captured.append(request)
            yield TextDelta("ok")
            yield StreamEnd(stop_reason="stop")

    agent = Agent(FakeProvider(), new_default_registry(tmp_path), stable_b, permission_mode="bypassPermissions")
    agent.dynamic_context_fn = host_b._dynamic_team_context
    conv = Conversation()
    conv.add_user("hello")
    asyncio.run(_drain(agent, conv))

    assert captured
    assert "Current teams:" not in captured[0].system.stable
    assert "Current teams:" in captured[0].system.environment
    assert "beta" in captured[0].system.environment


def test_user_custom_instructions_do_not_truncate_project_instructions():
    user_custom = "U" * (USER_INSTRUCTION_BYTES - 200)
    project_tail = "PROJECT_TAIL_MARKER_XYZ"
    project_body = ("P" * (INSTRUCTION_BYTES - 1000)) + "\n" + project_tail

    prompt = build_system_prompt(
        instructions=project_body,
        user_instructions=user_custom,
        directive="能力模式：极致深度分析。",
    )
    assert project_tail in prompt
    assert "【用户全局自定义指令】" in prompt
    assert "能力模式：极致深度分析。" in prompt


def test_image_elision_dual_watermark_one_way_latch_preserves_prefix_under_low_pressure(tmp_path):
    runtime = new_session_runtime(tmp_path)
    messages: list[Message] = []

    # Turn 1 reads 1 screenshot; Turn 2 reads 1 screenshot; Turn 3 reads 1 screenshot.
    # Total live images == 3 (earlier == 2 <= TOOL_IMAGE_KEEP_RECENT, live <= 6):
    # ZERO earlier images should be mutated so KV prompt cache prefix stays intact.
    for turn_idx in range(3):
        messages.append(Message("user", f"turn {turn_idx}"))
        shot = ImageBlock("image/png", f"IMG_{turn_idx}_" + ("A" * 200), f"s{turn_idx}.png")
        messages.append(Message("assistant", "", tool_uses=[ToolUseBlock(f"t-{turn_idx}", "read_image", {"path": f"s{turn_idx}.png"})]))
        messages.append(Message("user", "", tool_results=[ToolResultBlock(f"t-{turn_idx}", "ok", False, image=shot)]))

    proj3, _ = offload_and_snip(messages, runtime)
    imgs3 = [m.tool_results[0].image for m in proj3 if m.tool_results]
    assert all(img is not None for img in imgs3)
    assert not runtime.replacements.elided_image_ids

    # Turn 4 pushes earlier images to 3 (> TOOL_IMAGE_KEEP_RECENT=2): batch-elides & latches!
    messages.append(Message("user", "turn 3"))
    shot3 = ImageBlock("image/png", "IMG_3_" + ("A" * 200), "s3.png")
    messages.append(Message("assistant", "", tool_uses=[ToolUseBlock("t-3", "read_image", {"path": "s3.png"})]))
    messages.append(Message("user", "", tool_results=[ToolResultBlock("t-3", "ok", False, image=shot3)]))

    proj4, _ = offload_and_snip(messages, runtime)
    imgs4 = [m.tool_results[0].image for m in proj4 if m.tool_results]
    assert imgs4[0] is None and imgs4[1] is None
    assert imgs4[2] is not None and imgs4[3] is not None
    assert runtime.replacements.elided_image_ids == {"t-0", "t-1"}
    assert runtime.replacements.image_elide_watermark > 0

    # Turn 5 adds 1 more image: latched t-0/t-1 stay elided, live earlier == 2 (t-2, t-3) <= 2,
    # so NO new image is elided on Turn 5 (prefix remains completely stable!).
    messages.append(Message("user", "turn 4"))
    shot4 = ImageBlock("image/png", "IMG_4_" + ("A" * 200), "s4.png")
    messages.append(Message("assistant", "", tool_uses=[ToolUseBlock("t-4", "read_image", {"path": "s4.png"})]))
    messages.append(Message("user", "", tool_results=[ToolResultBlock("t-4", "ok", False, image=shot4)]))

    proj5, _ = offload_and_snip(messages, runtime)
    imgs5 = [m.tool_results[0].image for m in proj5 if m.tool_results]
    assert imgs5[0] is None and imgs5[1] is None
    assert imgs5[2] is not None and imgs5[3] is not None and imgs5[4] is not None
    assert runtime.replacements.elided_image_ids == {"t-0", "t-1"}

    # Preview projection must not mutate live ledger.
    preview_rt = runtime.projection_preview()
    assert preview_rt.replacements.elided_image_ids == {"t-0", "t-1"}
    preview_rt.replacements.elided_image_ids.add("preview-only")
    assert "preview-only" not in runtime.replacements.elided_image_ids


def test_freeze_midturn_tools_keeps_anthropic_tool_list_stable_across_iterations(tmp_path):
    class FrozenProvider:
        name = model = "claude-test"
        capabilities = frozenset({"tool_use", "vision"})
        context_window = 200_000
        freeze_midturn_tools = True

        def __init__(self) -> None:
            self.requests = []

        async def stream(self, request):
            self.requests.append(request)
            if len(self.requests) == 1:
                yield ToolCallComplete("w1", "write", {"path": "result.txt", "content": "42"})
                yield StreamEnd(stop_reason="tool_calls")
            else:
                yield TextDelta("done")
                yield StreamEnd(stop_reason="stop")

    provider = FrozenProvider()
    agent = Agent(
        provider,
        new_default_registry(tmp_path),
        permission_mode="bypassPermissions",
        tool_loading="adaptive",
    )
    conv = Conversation()
    conv.add_user("保存结果并验收")
    asyncio.run(_drain(agent, conv))

    assert len(provider.requests) == 2
    assert [t["name"] for t in provider.requests[0].tools] == [t["name"] for t in provider.requests[1].tools]
    assert "discover_tools" in provider.requests[1].reminder
    assert "verify_task" in provider.requests[1].reminder


def test_pending_choice_exempts_ui_recovery_and_spec_audit(tmp_path):
    class ChoiceProvider:
        name = model = "demo"
        capabilities = frozenset({"tool_use", "vision"})
        context_window = 128_000

        def __init__(self) -> None:
            self.calls = 0

        async def stream(self, request):
            self.calls += 1
            if self.calls == 1:
                yield ToolCallComplete(
                    "w1",
                    "write",
                    {"path": "index.html", "content": "<!doctype html><html><body><h1>Hi</h1></body></html>"},
                )
                yield StreamEnd(stop_reason="tool_calls")
            else:
                yield TextDelta("继续前请确认你希望采用哪种视觉风格方向？\n\n1. 极简工业风\n2. 温暖手工风")
                yield StreamEnd(stop_reason="stop")

    provider = ChoiceProvider()
    agent = Agent(provider, new_default_registry(tmp_path), permission_mode="bypassPermissions")
    conv = Conversation()
    conv.add_user("帮我做一个交互网页")
    asyncio.run(_drain(agent, conv))

    # Must stop immediately on the user-choice turn (no synthetic ui_recovery retry!).
    assert provider.calls == 2
    assert "极简工业风" in conv.history[-1].content


def test_plan_mode_permission_check_runs_once_per_plan_file_write(tmp_path):
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / "user", mode="plan")
    check_calls: list[tuple[str, dict]] = []
    orig_check = engine.check

    def counting_check(tool_name, arguments):
        check_calls.append((tool_name, dict(arguments)))
        return orig_check(tool_name, arguments)

    engine.check = counting_check  # type: ignore[method-assign]

    class PlanProvider:
        name = model = "demo"
        capabilities = frozenset({"tool_use"})
        context_window = 128_000

        def __init__(self) -> None:
            self.step = 0

        async def stream(self, request):
            self.step += 1
            if self.step == 1:
                yield ToolCallComplete(
                    "p1",
                    "write",
                    {"path": ".codepulse/plans/design.md", "content": "# Plan\n"},
                )
                yield StreamEnd(stop_reason="tool_calls")
            else:
                yield TextDelta("plan written")
                yield StreamEnd(stop_reason="stop")

    registry = new_default_registry(tmp_path)
    agent = Agent(PlanProvider(), registry, permission_engine=engine)
    conv = Conversation()
    conv.add_user("写一份方案")
    asyncio.run(_drain(agent, conv, mode=PlanMode.PLAN))

    write_checks = [c for c in check_calls if c[0] == "write"]
    # Previously PlanMode.PLAN called check() twice inside _execute_tool (plus pre-check if any).
    # Ensure check() is called at most once for the write tool execution.
    assert len(write_checks) == 1
    assert (tmp_path / ".codepulse" / "plans" / "design.md").is_file()


async def _drain(agent: Agent, conv: Conversation, *, mode: PlanMode = PlanMode.NORMAL) -> list:
    return [ev async for ev in agent.run(conv, mode=mode)]
