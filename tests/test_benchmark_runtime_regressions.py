"""Offline regressions for the public harness trials. No model or service required."""
import asyncio
from types import SimpleNamespace as NS

import pytest

from codepulse.agent import Agent, AgentOptions
from codepulse.agent.budget import TurnLimits
from codepulse.config import ProviderConfig
from codepulse.conversation import Conversation
from codepulse.llm import Message, Request, StreamEnd, TextDelta, ThinkingDelta, ToolCallComplete
from codepulse.llm.errors import ResponseIncompleteError
from codepulse.llm.openai_compat_provider import OpenAICompatProvider
from codepulse.permission import PermissionEngine
from codepulse.tool import BaseTool, Registry, Result


class Replay:
    name = model = "offline"
    context_window = 200_000
    _max_output_tokens = 8192

    def __init__(self, *rounds):
        self.rounds = iter(rounds)
        self.sent = []

    async def stream(self, request):
        self.sent.append((request.max_output_tokens, request.system.environment, request.reminder))
        for event in next(self.rounds):
            if isinstance(event, Exception):
                raise event
            yield event


class Change(BaseTool):
    name = "change_items"
    description = "Apply a transaction to the specified group."
    read_only = False
    parameters = {"type": "object", "properties": {"group": {"type": "string"}}, "required": ["group"]}

    def __init__(self, root):
        super().__init__(root)
        self.changes = []

    async def _execute(self, args):
        self.changes.append(args)
        return Result("ok")


def drive(root, provider, *, tool=None, cap=None, batch=False, check=None, prompt=None, task="Process the request"):
    registry = Registry(root)
    if tool:
        registry.register(tool)
    engine = PermissionEngine(root, mode="default" if prompt else "bypassPermissions", sandbox=registry.sandbox)
    if check:
        engine.bind_effect_check(tool.name, check)
    agent = Agent(provider, registry, "system", cwd=str(root), permission_engine=engine,
                  permission_prompt=prompt, options=AgentOptions(
                      include_environment=False, tool_loading="full", stop_after_tool_batch=batch,
                      turn_limits=TurnLimits(max_output_tokens_per_request=cap)))
    conv = Conversation()
    conv.add_user(task)

    async def collect():
        return [ev async for ev in agent.run(conv)]

    events = asyncio.run(collect())
    return events, conv, agent


@pytest.mark.parametrize("cap", [0, -1, 1.5, True])
def test_invalid_ceiling(cap):
    with pytest.raises(ValueError):
        TurnLimits(max_output_tokens_per_request=cap)


@pytest.mark.parametrize("cap", [2048, 4096])
def test_retry_cannot_raise_budget_past_hard_cap(tmp_path, cap):
    usage = StreamEnd(stop_reason="length", input_tokens=42, output_tokens=cap, usage_available=True)
    provider = Replay(*[[ThinkingDelta("step " * 500), ResponseIncompleteError(
        "length", output_limit=cap, usage=usage)] for _ in range(2)])
    events, _, _ = drive(tmp_path, provider, cap=cap, task="做一个可以旋转缩放的低多边形 3D 林间小屋场景")
    assert [x[0] for x in provider.sent] == [cap, cap]
    assert sum(x.input_tokens for x in events) == 84
    assert sum(x.output_tokens for x in events) == 2 * cap
    notices = [ev.notice for ev in events if ev.notice_kind == "retry"]
    assert len(notices) == 1 and f"保持上限 {cap:,}" in notices[0]
    error = events[-1].err
    assert isinstance(error, ResponseIncompleteError)
    assert error.retries == 1 and error.output_limit == cap and f"{cap:,}" in str(error)


def test_partial_growth_and_success(tmp_path):
    provider = Replay([TextDelta("partial"), ResponseIncompleteError("length")],
                      [TextDelta("finished"), StreamEnd(output_tokens=1)])
    provider._max_output_tokens = 2048
    events, _, _ = drive(tmp_path, provider, cap=3000)
    assert [x[0] for x in provider.sent] == [2048, 3000]
    assert events[-1].done and not events[-1].err


def transaction():
    return [ToolCallComplete("tx", "change_items", {"group": "g"}), StreamEnd(stop_reason="tool_calls")]


def test_single_batch_does_not_request_closing_answer(tmp_path):
    tool = Change(tmp_path)
    provider = Replay(transaction())
    events, conv, agent = drive(tmp_path, provider, tool=tool, batch=True)
    assert len(provider.sent) == 1
    assert "运行环境：" not in provider.sent[0][1]
    assert "日期:" not in provider.sent[0][1]
    assert tool.changes == [{"group": "g"}]
    assert conv.history[-1].tool_results[0].tool_use_id == "tx"
    assert events[-1].outcome == "tools_returned" and events[-1].stop_reason == "tool_batch"
    assert agent.completion_report["status"] == "partial"


def test_regular_run_still_consumes_feedback(tmp_path):
    provider = Replay(transaction(), [TextDelta("Done."), StreamEnd()])
    events, _, _ = drive(tmp_path, provider, tool=Change(tmp_path))
    assert len(provider.sent) == 2
    assert events[-1].outcome == "answered"


@pytest.mark.parametrize("widen_while_waiting", [False, True])
def test_confirmed_subset_never_authorizes_entire_group(tmp_path, widen_while_waiting):
    approved = {"item1"}
    targets = {"g": {"item1"} if widen_while_waiting else {"item1", "item2"}}
    tool = Change(tmp_path)

    async def approve(_):
        targets["g"].add("item2")
        return "allow_once"

    events, conv, _ = drive(tmp_path, Replay(transaction()), tool=tool, batch=True,
                            check=lambda args: targets[args["group"]] <= approved,
                            prompt=approve if widen_while_waiting else None)
    assert not events[-1].err
    assert not tool.changes
    result = conv.history[-1].tool_results[0]
    assert result.is_error and "确认范围" in result.content


def test_effect_check_cannot_grant_or_mutate_args_and_fails_closed(tmp_path):
    parent = PermissionEngine(tmp_path)
    parent.register_custom_tool("operation")
    child = PermissionEngine(tmp_path, parent=parent)
    child.register_custom_tool("operation")
    original = {"targets": ["one"]}

    def check(args):
        args["targets"].append("two")
        return True

    parent.bind_effect_check("operation", check)
    assert parent.check("operation", original).effect == "ask"
    assert original == {"targets": ["one"]}
    parent.bind_effect_check("operation", lambda args: args["unknown"])
    assert child.check("operation", original).code == "effect_unverified"


@pytest.mark.parametrize("reported", [False, True])
def test_openai_compat_keeps_usage_on_length_without_success(monkeypatch, reported):
    class Stream:
        async def __aiter__(self):
            yield NS(choices=[NS(delta=None, finish_reason="length")], usage=None)
            if reported:
                yield NS(choices=[], usage=NS(prompt_tokens=52, completion_tokens=100))
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_):
            pass

    async def create(**kwargs):
        assert kwargs["max_tokens"] == 100
        return Stream()

    client = NS(chat=NS(completions=NS(create=create)))
    monkeypatch.setattr("codepulse.llm.openai_compat_provider.AsyncOpenAI", lambda **_: client)
    provider = OpenAICompatProvider(ProviderConfig("offline", "openai-compat", "local", "demo"))

    async def collect():
        req = Request(messages=[Message("user", "demo")], max_output_tokens=100)
        async for ev in provider.stream(req):
            assert not isinstance(ev, StreamEnd)

    with pytest.raises(ResponseIncompleteError) as info:
        asyncio.run(collect())
    assert info.value.output_limit == 100
    if reported:
        assert (info.value.usage.input_tokens, info.value.usage.output_tokens) == (52, 100)
    else:
        assert info.value.usage is None


def test_retry_uses_only_current_capabilities(tmp_path):
    provider = Replay([ThinkingDelta("step " * 500), ResponseIncompleteError("length")],
                      transaction())
    events, _, _ = drive(tmp_path, provider, tool=Change(tmp_path), batch=True, cap=4096)
    assert events[-1].outcome == "tools_returned"
    reminder = provider.sent[1][2]
    assert "一个可验证的小步骤" in reminder
    assert "write" not in reminder and "edit" not in reminder


def test_approval_callback_cannot_expand_the_pending_arguments(tmp_path):
    tool = Change(tmp_path)
    original = transaction()

    async def approve(_):
        original[0].arguments["group"] = "everything"
        return "allow_once"

    events, _, _ = drive(tmp_path, Replay(original), tool=tool, batch=True, prompt=approve)
    assert not events[-1].err
    assert original[0].arguments["group"] == "everything"
    assert tool.changes == [{"group": "g"}]
