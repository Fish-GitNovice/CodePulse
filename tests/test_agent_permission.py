import asyncio
import json

import pytest

from codepulse.agent import Agent
from codepulse.conversation import Conversation
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from codepulse.permission import PermissionEngine
from codepulse.tool import new_default_registry


class Provider:
    model = name = "offline"

    def __init__(self, scripts):
        self.scripts, self.requests = scripts, []

    async def stream(self, request):
        self.requests.append(request)
        for event in self.scripts[len(self.requests) - 1]:
            yield event


def collect(tmp_path, scripts, prompt=None, engine=None, tool_loading=None):
    provider = Provider(scripts)
    conv = Conversation()
    conv.add_user("task")
    agent = Agent(provider, new_default_registry(tmp_path), permission_engine=engine, permission_prompt=prompt,
                  tool_loading=tool_loading)
    events = asyncio.run(run(agent, conv))
    return provider, conv, events


async def run(agent, conv):
    return [event async for event in agent.run(conv)]


def test_once_prompts_again_on_same_file_and_denial_continues_loop(tmp_path):
    requests = []
    async def prompt(request):
        requests.append(request)
        return "allow_once" if len(requests) == 1 else "deny"
    scripts = [
        [ToolCallComplete("first", "write", {"path": "file", "content": "one"}), StreamEnd(stop_reason="tool_calls")],
        [ToolCallComplete("second", "write", {"path": "file", "content": "two"}), StreamEnd(stop_reason="tool_calls")],
        [TextDelta("kept the first change"), StreamEnd()],
    ]
    provider, conv, events = collect(tmp_path, scripts, prompt)
    assert len(requests) == 2
    assert (tmp_path / "file").read_text() == "one"
    results = provider.requests[2].messages[-1].tool_results
    assert results[0].tool_use_id == "second"
    assert json.loads(results[0].content)["code"] == "permission_denied"
    assert conv.history[-1].content == "kept the first change"
    assert events[-1].done and not any(event.err for event in events)


def test_agent_defaults_to_permissions_when_no_engine_or_prompt_supplied(tmp_path):
    _, _, events = collect(tmp_path, [
        [ToolCallComplete("write", "write", {"path": "file", "content": "x"}), StreamEnd(stop_reason="tool_calls")],
        [TextDelta("could not write"), StreamEnd()],
    ])
    assert not (tmp_path / "file").exists()
    assert next(event.tool.result for event in events if event.tool and event.tool.result).code == "permission_denied"


def test_permanent_allow_survives_new_agent_and_retains_file_scope(tmp_path):
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / "user")
    async def approve(request):
        return "allow_always"
    call = lambda ident, path: [ToolCallComplete(ident, "write", {"path": path, "content": "x"}), StreamEnd(stop_reason="tool_calls")]
    collect(tmp_path, [call("first", "file"), [TextDelta("done"), StreamEnd()]], approve, engine)
    fresh = PermissionEngine(tmp_path, user_dir=tmp_path / "user")
    _, _, events = collect(tmp_path, [call("second", "file"), call("third", "other"), [TextDelta("done"), StreamEnd()]], engine=fresh)
    assert (tmp_path / "file").exists() and not (tmp_path / "other").exists()
    results = [event.tool.result for event in events if event.tool and event.tool.result]
    assert [result.code for result in results] == ["ok", "permission_denied"]


def test_plan_mode_hides_writes_and_rejects_model_bypassing_definitions(tmp_path):
    provider, _, events = collect(tmp_path, [
        [ToolCallComplete("write", "write", {"path": "file", "content": "x"}), StreamEnd(stop_reason="tool_calls")],
        [TextDelta("plan only"), StreamEnd()],
    ], engine=PermissionEngine(tmp_path, "plan", user_dir=tmp_path / "user"), tool_loading='full')
    # Git 工具入库后，5 个只读查询（status/diff/log/branches/remotes）也进规划模式；
    # 写类 git 工具（stage/commit/…）与其它写入一样仍然被挡在外面。
    assert {tool["name"] for tool in provider.requests[0].tools} == {"read", "read_image", "review_ui", "read_document_image", "validate_file", "find", "search", "ask_user", "update_plan", "web_search", "web_fetch", "get_weather", "browser_snapshot", "schedule_list", "verify_task", "task_executions", "read_process", "git_status", "git_diff", "git_log", "git_branches", "git_remotes"}
    assert provider.requests[0].reminder
    assert not (tmp_path / "file").exists()
    assert next(event.tool.result for event in events if event.tool and event.tool.result).code == "plan_mode_blocked"


def test_cancel_while_waiting_for_approval_balances_tool_history(tmp_path):
    async def check():
        entered = asyncio.Event()
        async def prompt(request):
            entered.set()
            await asyncio.Event().wait()
        provider = Provider([[ToolCallComplete("write", "write", {"path": "file", "content": "x"}), StreamEnd(stop_reason="tool_calls")]])
        conv = Conversation()
        conv.add_user("task")
        task = asyncio.create_task(run(Agent(provider, new_default_registry(tmp_path), permission_prompt=prompt), conv))
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        events = await task
        assert events[-1].stop_reason == "cancelled"
        result = conv.messages()[-2].tool_results[0]
        assert result.tool_use_id == "write" and result.is_error
        assert not (tmp_path / "file").exists()
    asyncio.run(check())


def test_cancel_after_successful_tool_keeps_actual_result(tmp_path):
    async def check():
        entered = asyncio.Event()
        async def approve(request):
            if request.arguments["path"] == "second.txt":
                entered.set()
                await asyncio.Event().wait()
            return "allow_once"
        provider = Provider([[
            ToolCallComplete("first", "write", {"path": "first.txt", "content": "completed"}),
            ToolCallComplete("second", "write", {"path": "second.txt", "content": "pending"}),
            StreamEnd(stop_reason="tool_calls"),
        ]])
        conv = Conversation()
        conv.add_user("task")
        agent = Agent(provider, new_default_registry(tmp_path), permission_prompt=approve,
                      permission_engine=PermissionEngine(tmp_path, user_dir=tmp_path / "user"))
        task = asyncio.create_task(run(agent, conv))
        await asyncio.wait_for(entered.wait(), 3)
        task.cancel()
        await task
        results = {result.tool_use_id: result for message in conv.messages() for result in message.tool_results}
        assert not results["first"].is_error
        assert results["second"].is_error
        assert (tmp_path / "first.txt").read_text() == "completed"
        assert not (tmp_path / "second.txt").exists()
    asyncio.run(check())


def test_cancel_streamed_text_persists_recoverable_partial_reply(tmp_path):
    from codepulse.sessions import save_session, load_session
    async def check():
        entered = asyncio.Event()
        class StreamingProvider:
            model = name = "offline"
            async def stream(self, request):
                yield TextDelta("已经收到的部分回复")
                entered.set()
                await asyncio.Event().wait()
        conv = Conversation()
        conv.add_user("解释任务")
        task = asyncio.create_task(run(Agent(StreamingProvider(), new_default_registry(tmp_path)), conv))
        await asyncio.wait_for(entered.wait(), 3)
        task.cancel()
        await task
        assert conv.history[-1].content == "已经收到的部分回复"
        assert conv.history[-1].turn_status == "cancelled"
        save_session(str(tmp_path), "partial-stop", conv)
        _, restored = load_session(str(tmp_path), "partial-stop")
        assert restored.history[-1].turn_status == "cancelled"
    asyncio.run(check())


def test_agent_options_and_runtime_configure_agent_and_keep_open_preview_builtin(tmp_path):
    from queue import Queue
    from codepulse.agent import AgentOptions, AgentRuntime
    from codepulse.tool.preview import OpenPreview

    registry = new_default_registry(tmp_path)
    registry.register(OpenPreview(tmp_path, Queue(), sandbox=registry.sandbox))
    engine = PermissionEngine(tmp_path, mode="default", user_dir=tmp_path / "user", sandbox=registry.sandbox)

    async def prompt(_req):
        return "deny"

    agent = Agent(
        Provider([]),
        registry,
        options=AgentOptions(
            cwd=str(tmp_path),
            max_iterations=7,
            origin="definition",
            dont_ask=True,
            allowed_tools=["read", "open_preview"],
            denied_tools=["write"],
            tool_loading="full",
        ),
        runtime=AgentRuntime(
            permission_engine=engine,
            permission_prompt=prompt,
        ),
    )

    assert agent.max_iterations == 7
    assert agent.origin == "definition"
    assert agent.dont_ask is True
    assert agent.allowed_tools == ["read", "open_preview"]
    assert agent.denied_tools == frozenset({"write"})
    assert agent.tool_loading == "full"
    assert agent.permission_engine is engine
    assert agent.permission_prompt is prompt
    assert "open_preview" not in engine.skill_tools
    assert engine.check("open_preview", {"url": "http://localhost:5173"}).code == "automation_confirmation"


def test_agent_mixed_arguments_preserve_precedence_without_mutating_inputs(tmp_path):
    from codepulse.agent import AgentOptions, AgentRuntime

    registry = new_default_registry(tmp_path)
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / "user", sandbox=registry.sandbox)
    options = AgentOptions(max_iterations=7, include_environment=False, allowed_tools=[], approval_ttl_seconds=9)
    runtime = AgentRuntime(permission_engine=engine)

    async def prompt(_request):
        return "deny"

    agent = Agent(
        Provider([]), registry, "old", system_prompt="new", options=options, runtime=runtime,
        version="legacy", max_iterations=3, max_parallel_tools=2, dont_ask=True,
        include_environment=True, allowed_tools=["write"], permission_engine=object(), permission_prompt=prompt,
    )
    assert (agent.system, agent.version, agent.max_iterations, agent.max_parallel_tools) == ("new", "legacy", 7, 2)
    assert agent.dont_ask and not agent.include_environment
    assert agent.allowed_tools == [] and agent.approval_ttl_seconds == 9
    assert agent.permission_engine is engine and agent.permission_prompt is prompt
    assert options.version == "" and not options.dont_ask and runtime.permission_prompt is None


def test_agent_rejects_unknown_or_options_only_keywords(tmp_path):
    for key in ("permission_promt", "stop_after_tool_batch", "approval_ttl_seconds"):
        with pytest.raises(TypeError, match=key):
            Agent(Provider([]), new_default_registry(tmp_path), **{key: True})
