"""项目评审 P2-12 / P2-13 / P3-29 / P3-30 / P3-33 的回归测试（docs/project-review.md）。

- P2-12：ReAct 末轮的工具结果原先没人消费——`iteration >= max_iterations` 时直接
  发一句系统提示返回，最后一轮工具的产出被静默丢弃。现在多跑一轮「收尾轮」，
  且收尾轮不下发工具。
- P2-13：拦截类 Hook 失败即放行。声明了 `reject: true` 的规则是显式否决闸门，
  它跑不出判定结果时必须按拒绝处理；普通规则的失败仍然只记日志。
- P3-29：工具级 Hook 必须严格配对，不允许只派发其中一个。
- P3-30：只读并发批次里的权限确认必须串行，否则同时弹好几个框。
- P3-33：复用队员时旧 Writer 的句柄必须关闭。
"""
from __future__ import annotations

import asyncio
import json
import sys

import pytest

from codepulse.agent import MAX_ITERATIONS_NOTICE, Agent, MaxTurnsReached
from codepulse.conversation import Conversation
from codepulse.hook import DispatchResult, Engine, Event as HookEvent, ExecutionResult, Executor
from codepulse.hook.rule import Action, Rule, ShellAction
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from codepulse.permission import PermissionEngine
from codepulse.team import Member
from codepulse.tool import new_default_registry


# ── 脚手架 ────────────────────────────────────────────────────

class ScriptedProvider:
    """按 `stream(request)` 形态实现；请求超出脚本长度时重复最后一段。"""

    name = model = "fake"
    context_window = 100_000

    def __init__(self, script: list[list]) -> None:
        self.script = script
        self.requests = []

    async def stream(self, request):
        index = min(len(self.requests), len(self.script) - 1)
        self.requests.append(request)
        for event in self.script[index]:
            if isinstance(event, Exception):
                raise event
            yield event


def run_turn(tmp_path, provider, *, prompt="做事", registry=None, **kwargs) -> tuple[Conversation, list]:
    conv = Conversation()
    conv.add_user(prompt)

    async def collect():
        async def approve(request):
            return "allow_once"

        agent = Agent(
            provider,
            registry or new_default_registry(tmp_path),
            "system",
            cwd=str(tmp_path),
            permission_prompt=approve,
            **kwargs,
        )
        return [event async for event in agent.run(conv)]

    return conv, asyncio.run(collect())


class RecordingExecutor:
    """记录执行顺序，替代真实进程/网络。"""

    def __init__(self, results: dict[str, ExecutionResult] | None = None) -> None:
        self.results = results or {}
        self.calls: list[str] = []

    async def run(self, rule, payload, *, blocking: bool) -> ExecutionResult:
        self.calls.append(rule.name)
        return self.results.get(rule.name, ExecutionResult())

    def event_names(self) -> list[str]:
        return list(self.calls)


def shell_rule(name: str, event: HookEvent, action_name: str = "x", **kwargs) -> Rule:
    return Rule(name, event, Action("shell", shell=ShellAction(action_name)), **kwargs)


# ── P2-12 末轮工具结果必须回灌模型 ─────────────────────────────

def test_final_round_feeds_the_last_tool_result_back_to_the_model(tmp_path):
    (tmp_path / "a.txt").write_text("hello", encoding="utf-8")
    provider = ScriptedProvider([
        [ToolCallComplete("a", "read", {"path": "a.txt"}), StreamEnd(stop_reason="tool_calls")],
        [TextDelta("文件内容是 hello"), StreamEnd()],
    ])

    conv, events = run_turn(tmp_path, provider, max_iterations=1)

    # 第二次请求就是收尾轮：工具表被清空，上一轮的工具结果作为最后一条消息发出去。
    assert len(provider.requests) == 2
    assert provider.requests[1].tools == []
    tool_results = provider.requests[1].messages[-1].tool_results
    assert [item.tool_use_id for item in tool_results] == ["a"]
    assert "hello" in tool_results[0].content
    # 收尾轮仍然报告轮次上限（子 Agent / 界面据此知道这轮是被截断的）。
    assert events[-1].done and events[-1].stop_reason == "max_iterations"
    # 模型基于末轮产出给的结论留在历史里，而不是被"到达上限"顶掉。
    assert conv.history[-1].content == "文件内容是 hello"
    assert MAX_ITERATIONS_NOTICE not in [message.content for message in conv.history]


def test_wrap_up_round_never_executes_stray_tool_calls(tmp_path):
    """端点忽略空工具表时模型可能继续返回工具调用：不能执行，也不能写进历史。"""
    (tmp_path / "a.txt").write_text("hello", encoding="utf-8")
    provider = ScriptedProvider([
        [ToolCallComplete("a", "read", {"path": "a.txt"}), StreamEnd(stop_reason="tool_calls")],
    ])

    conv, events = run_turn(tmp_path, provider, max_iterations=1)

    assert len(provider.requests) == 2
    assert events[-1].stop_reason == "max_iterations"
    # 提示语带上本轮实际上限，但前缀仍是判定用的常量（子 Agent / 界面据此识别）。
    assert events[-1].notice.startswith(MAX_ITERATIONS_NOTICE)
    assert "1 轮" in events[-1].notice
    assert not events[-1].text
    assert conv.history[-1].content == ''
    assert [message.role for message in conv.history] == ["user", "assistant", "user", "assistant"]
    # 只执行过一次工具：收尾轮的工具调用被丢弃。
    assert len([message for message in conv.history if message.tool_results]) == 1
    # 没有留下"有调用没结果"的悬空 assistant（否则下一次请求直接失效）。
    assert not conv.history[-1].tool_uses


def test_natural_stop_does_not_spend_the_wrap_up_round(tmp_path):
    provider = ScriptedProvider([[TextDelta("直接回答"), StreamEnd()]])

    conv, events = run_turn(tmp_path, provider, max_iterations=5)

    assert len(provider.requests) == 1
    assert events[-1].done and events[-1].stop_reason != "max_iterations"
    assert conv.history[-1].content == "直接回答"


def test_unknown_tool_limit_still_wins_over_the_wrap_up_round(tmp_path):
    """未知工具上限先于轮次上限判定：模型卡在幻觉工具上时不再多问一轮。"""
    provider = ScriptedProvider([
        [ToolCallComplete("a", "no_such_tool", {}), StreamEnd(stop_reason="tool_calls")],
    ])

    conv, events = run_turn(tmp_path, provider, max_iterations=1, max_unknown_tool_rounds=1)

    assert len(provider.requests) == 1
    assert events[-1].stop_reason == "unknown_tool_limit"
    assert conv.history[-1].turn_status == events[-1].outcome == "blocked"


def test_subagent_final_text_carries_the_last_round_output(tmp_path):
    provider = ScriptedProvider([
        [ToolCallComplete("a", "find", {"pattern": "*"}), StreamEnd(stop_reason="tool_calls")],
        [ToolCallComplete("b", "find", {"pattern": "*"}), StreamEnd(stop_reason="tool_calls")],
        [TextDelta("总结：目录里只有 a.txt"), StreamEnd()],
    ])
    agent = Agent(provider, new_default_registry(tmp_path), "system", cwd=str(tmp_path), max_turns=2, origin="definition")

    async def run():
        return await agent.run_to_completion(Conversation(), "看看目录")

    with pytest.raises(MaxTurnsReached) as excinfo:
        asyncio.run(run())
    assert excinfo.value.final_text == "总结：目录里只有 a.txt"


# ── P2-13 拦截类 Hook 失败必须 fail-closed ─────────────────────

def test_reject_rule_failure_blocks_the_tool(tmp_path):
    executor = RecordingExecutor({"gate": ExecutionResult(error="exit 3: boom")})
    engine = Engine([shell_rule("gate", HookEvent.PRE_TOOL_USE, reject=True)], executor=executor)

    result = asyncio.run(engine.dispatch(HookEvent.PRE_TOOL_USE, {}))

    assert result.blocked and result.hook_name == "gate"
    assert "拦截判定失败" in result.reason and "exit 3" in result.reason


def test_plain_rule_failure_still_passes_and_later_rules_run():
    """没有 reject 的规则失败仍然只记日志——这是既有契约，不能被 fail-closed 吃掉。"""
    executor = RecordingExecutor({"bad": ExecutionResult(error="exit 3: boom")})
    engine = Engine(
        [shell_rule("bad", HookEvent.PRE_TOOL_USE), shell_rule("after", HookEvent.PRE_TOOL_USE)],
        executor=executor,
    )

    result = asyncio.run(engine.dispatch(HookEvent.PRE_TOOL_USE, {}))

    assert not result.blocked
    assert executor.event_names() == ["bad", "after"]


def test_reject_failure_is_fail_closed_through_the_real_executor(tmp_path):
    script = tmp_path / "boom.py"
    script.write_text("import sys\nprint('boom', file=sys.stderr)\nsys.exit(3)\n", encoding="utf-8")
    rule = Rule(
        "gate",
        HookEvent.PRE_TOOL_USE,
        Action("shell", shell=ShellAction(f'"{sys.executable}" "{script}"')),
        reject=True,
    )
    engine = Engine([rule], executor=Executor())

    result = asyncio.run(engine.dispatch(HookEvent.PRE_TOOL_USE, {"tool_name": "run"}))

    assert result.blocked and "exit 3" in result.reason


def test_reject_rule_that_returns_its_verdict_still_blocks_with_that_reason(tmp_path):
    """reject 闸门的正常路径没有被 fail-closed 改动波及：退出码 0 仍然按拦截处理。"""
    script = tmp_path / "gate.py"
    script.write_text("import sys\nprint('policy says no', file=sys.stderr)\n", encoding="utf-8")
    rule = Rule(
        "gate",
        HookEvent.PRE_TOOL_USE,
        Action("shell", shell=ShellAction(f'"{sys.executable}" "{script}"')),
        reject=True,
    )
    engine = Engine([rule], executor=Executor())

    result = asyncio.run(engine.dispatch(HookEvent.PRE_TOOL_USE, {"tool_name": "run"}))

    assert result.blocked and result.reason == "policy says no"


class ExplodingEngine:
    """每次派发都抛异常，用来模拟引擎自身的意外故障。"""

    async def dispatch(self, event, payload):
        raise RuntimeError("engine exploded")


class StopExplodingEngine:
    """只在 Stop 上炸：非拦截事件的失败必须继续被吞掉。"""

    def __init__(self) -> None:
        self.events: list[HookEvent] = []

    async def dispatch(self, event, payload):
        self.events.append(event)
        if event is HookEvent.STOP:
            raise RuntimeError("boom")
        return DispatchResult()


def test_agent_blocks_the_tool_when_a_blocking_hook_dispatch_explodes(tmp_path):
    provider = ScriptedProvider([
        [ToolCallComplete("a", "write", {"path": "a.txt", "content": "x"}), StreamEnd(stop_reason="tool_calls")],
        [TextDelta("换个方式"), StreamEnd()],
    ])

    conv, events = run_turn(tmp_path, provider, hook_engine=ExplodingEngine())

    assert not (tmp_path / "a.txt").exists()
    payload = json.loads(conv.history[2].tool_results[0].content)
    assert payload["is_error"] is True and payload["code"] == "hook_blocked"
    assert "未能完成判定" in payload["content"]


def test_agent_swallows_errors_from_non_blocking_hook_events(tmp_path):
    provider = ScriptedProvider([[TextDelta("你好"), StreamEnd()]])
    engine = StopExplodingEngine()

    conv, events = run_turn(tmp_path, provider, hook_engine=engine)

    assert events[-1].done
    assert conv.history[-1].content == "你好"
    assert engine.events.count(HookEvent.STOP) == 1


# ── P3-29 PreToolUse / PostToolUse 严格配对 ────────────────────

class RecordingEngine:
    """记录派发过的事件，返回空判定。"""

    def __init__(self) -> None:
        self.events: list[HookEvent] = []

    async def dispatch(self, event, payload):
        self.events.append(event)
        return DispatchResult()


def test_tools_outside_the_allowed_list_fire_neither_hook(tmp_path):
    """allowed/denied 名单挡住的调用进不了 Hook 语义：两个事件都不派发。"""
    provider = ScriptedProvider([
        [ToolCallComplete("a", "write", {"path": "a.txt", "content": "x"}), StreamEnd(stop_reason="tool_calls")],
        [TextDelta("done"), StreamEnd()],
    ])
    engine = RecordingEngine()

    conv, _ = run_turn(tmp_path, provider, hook_engine=engine, allowed_tools=["read"])

    assert HookEvent.PRE_TOOL_USE not in engine.events
    assert HookEvent.POST_TOOL_USE not in engine.events
    assert json.loads(conv.history[2].tool_results[0].content)["code"] == "tool_filtered"


def test_tools_rejected_by_tool_filter_skip_both_hooks(tmp_path):
    """团队过滤应先于两种工具 Hook 生效。"""
    provider = ScriptedProvider([
        [ToolCallComplete("a", "write", {"path": "a.txt", "content": "x"}), StreamEnd(stop_reason="tool_calls")],
        [TextDelta("done"), StreamEnd()],
    ])
    engine = RecordingEngine()

    conv, _ = run_turn(tmp_path, provider, hook_engine=engine, tool_filter=lambda name: name != "write")

    assert HookEvent.PRE_TOOL_USE not in engine.events
    assert HookEvent.POST_TOOL_USE not in engine.events
    assert json.loads(conv.history[2].tool_results[0].content)["code"] == "tool_filtered"
    assert not (tmp_path / "a.txt").exists()


# ── P3-30 并发批次里的确认必须串行 ─────────────────────────────

def test_concurrent_read_only_approvals_are_serialized(tmp_path):
    project = tmp_path / "project"
    (project / ".codepulse").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    targets = []
    for index in range(3):
        target = outside / f"{index}.txt"
        target.write_text("hello", encoding="utf-8")
        targets.append(target)

    registry = new_default_registry(project)
    engine = PermissionEngine(project, sandbox=registry.sandbox, user_dir=tmp_path / "no-user")
    provider = ScriptedProvider([
        [ToolCallComplete(str(i), "read", {"path": str(target)}) for i, target in enumerate(targets)]
        + [StreamEnd(stop_reason="tool_calls")],
        [TextDelta("done"), StreamEnd()],
    ])
    state = {"active": 0, "peak": 0, "answers": 0}

    async def approve(request):
        state["active"] += 1
        state["peak"] = max(state["peak"], state["active"])
        await asyncio.sleep(0.02)
        state["active"] -= 1
        state["answers"] += 1
        return "allow_once"

    conv = Conversation()
    conv.add_user("读三个文件")

    async def collect():
        agent = Agent(
            provider, registry, "system",
            cwd=str(project), permission_engine=engine, permission_prompt=approve,
        )
        return [event async for event in agent.run(conv)]

    asyncio.run(collect())

    # 三个项目外读取都是只读工具，会进同一个并发批次；确认必须一个一个来。
    assert state["answers"] == 3
    assert state["peak"] == 1


# ── P3-33 复用队员时关闭旧 Writer ──────────────────────────────

def _team_runtime(root):
    """搭一个最小的 TeamRuntime：只为了拿到 `_conversation` 的 Writer 记账。"""
    from codepulse.agent.agent_tool import AgentTool, SubAgentHost
    from codepulse.subagent import load_catalog
    from codepulse.task import Manager as TaskManager
    from codepulse.team import TeamManager
    from codepulse.team.runtime import TeamRuntime

    registry = new_default_registry(root)
    engine = PermissionEngine(root, user_dir=root / "no-user", mode="bypassPermissions")
    host = SubAgentHost(ScriptedProvider([[StreamEnd()]]), registry, permission_engine=engine, cwd=str(root))
    manager = TeamManager(root)
    agent_tool = AgentTool(
        load_catalog(root, user_dir=root / "no-user"), TaskManager(), lambda: host, team_mgr=manager
    )
    return TeamRuntime(manager, agent_tool)


def test_reusing_a_member_closes_the_previous_writer(tmp_path):
    team_runtime = _team_runtime(tmp_path)
    member = Member("alice", session_id="session-1")

    first_conv = team_runtime._conversation(member)
    writer = team_runtime.writers[member.agent_id]
    assert not writer._file.closed

    second_conv = team_runtime._conversation(member)

    assert writer._file.closed, "旧 Writer 的句柄必须释放，否则每续派一次泄漏一个"
    assert team_runtime.writers[member.agent_id] is not writer
    assert second_conv.on_append == team_runtime.writers[member.agent_id].append
    assert first_conv is not second_conv
