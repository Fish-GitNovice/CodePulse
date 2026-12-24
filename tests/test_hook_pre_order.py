"""Tests for Phase 7 (N-4): PreToolUse ordering, card warning, and beforeApproval opt-out."""
from __future__ import annotations

import asyncio

import pytest

from codepulse.conversation import Conversation
from codepulse.hook import Event as HookEvent
from codepulse.hook.loader import _compile_rule, _load_file
from codepulse.hook.rule import Action, DispatchResult, PromptAction, Rule
from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
from test_backend_chain import Provider, agent_for


class _RecordingHookEngine:
    def __init__(self, rules):
        self.rules = list(rules)
        self.calls: list[tuple[HookEvent, bool | None]] = []

    async def dispatch(self, event, payload=None, *, before_approval=None):
        self.calls.append((event, before_approval))
        return DispatchResult()


def test_hard_deny_skips_pre_and_post_tool_use_hooks(tmp_path):
    (tmp_path / ".env").write_text("SECRET=1", encoding="utf-8")
    hook_rule = Rule("log-pre", HookEvent.PRE_TOOL_USE, Action("prompt", prompt=PromptAction("hi")))
    hooks = _RecordingHookEngine([hook_rule])
    provider = Provider([
        [ToolCallComplete("r1", "read", {"path": ".env"}), StreamEnd("tool_calls")],
        [TextDelta("denied"), StreamEnd()],
    ])
    agent = agent_for(tmp_path, provider, hook_engine=hooks)
    agent.permission_engine.set_mode("default")
    conv = Conversation()
    conv.add_user("read env")

    asyncio.run(asyncio.wait_for(_collect(agent, conv), 3))
    assert not any(ev is HookEvent.PRE_TOOL_USE for ev, _ in hooks.calls)
    assert not any(ev is HookEvent.POST_TOOL_USE for ev, _ in hooks.calls)


def test_ask_dispatches_pre_hook_and_adds_reason_notice(tmp_path):
    hook_rule = Rule("audit-pre", HookEvent.PRE_TOOL_USE, Action("prompt", prompt=PromptAction("hi")))
    hooks = _RecordingHookEngine([hook_rule])
    seen_reasons: list[str] = []
    order: list[str] = []

    orig_dispatch = hooks.dispatch

    async def tracked_dispatch(event, payload=None, *, before_approval=None):
        if event is HookEvent.PRE_TOOL_USE:
            order.append("pre_hook")
        return await orig_dispatch(event, payload, before_approval=before_approval)

    hooks.dispatch = tracked_dispatch  # type: ignore[method-assign]

    async def prompt(req):
        order.append("ask")
        seen_reasons.append(req.reason)
        return "deny"

    provider = Provider([
        [ToolCallComplete("w1", "write", {"path": "a.txt", "content": "x"}), StreamEnd("tool_calls")],
        [TextDelta("ok"), StreamEnd()],
    ])
    agent = agent_for(tmp_path, provider, hook_engine=hooks, permission_prompt=prompt)
    agent.permission_engine.set_mode("default")
    conv = Conversation()
    conv.add_user("write")

    asyncio.run(asyncio.wait_for(_collect(agent, conv), 3))
    assert order == ["pre_hook", "ask"]
    assert seen_reasons and "会先执行 1 条 Hook" in seen_reasons[0]


def test_before_approval_false_runs_only_after_allow_and_never_on_deny(tmp_path):
    deferred_rule = Rule(
        "after-ok",
        HookEvent.PRE_TOOL_USE,
        Action("prompt", prompt=PromptAction("hi")),
        before_approval=False,
    )

    for decision, expected_pre in (("deny", False), ("allow_once", True)):
        hooks = _RecordingHookEngine([deferred_rule])
        order: list[str] = []

        orig_dispatch = hooks.dispatch

        async def tracked_dispatch(event, payload=None, *, before_approval=None, _o=order, _orig=orig_dispatch):
            if event is HookEvent.PRE_TOOL_USE:
                _o.append(f"pre:{before_approval}")
            elif event is HookEvent.POST_TOOL_USE:
                _o.append("post")
            return await _orig(event, payload, before_approval=before_approval)

        hooks.dispatch = tracked_dispatch  # type: ignore[method-assign]

        async def prompt(_req, _o=order, _d=decision):
            _o.append("ask")
            return _d

        provider = Provider([
            [ToolCallComplete("w1", "write", {"path": f"{decision}.txt", "content": "x"}), StreamEnd("tool_calls")],
            [TextDelta("done"), StreamEnd()],
        ])
        agent = agent_for(tmp_path, provider, hook_engine=hooks, permission_prompt=prompt)
        agent.permission_engine.set_mode("default")
        conv = Conversation()
        conv.add_user("write")
        asyncio.run(asyncio.wait_for(_collect(agent, conv), 3))
        if expected_pre:
            assert order == ["ask", "pre:False", "post"]
        else:
            assert order == ["ask"]


def test_reject_with_before_approval_false_is_rejected_by_loader(tmp_path, capsys):
    entry = {
        "name": "bad-rule",
        "event": "PreToolUse",
        "reject": True,
        "beforeApproval": False,
        "action": {"type": "shell", "command": "echo no"},
    }
    with pytest.raises(ValueError, match="beforeApproval"):
        _compile_rule(entry, "hooks.yaml", set())

    hook_file = tmp_path / "hooks.yaml"
    hook_file.write_text(
        "hooks:\n"
        "  - name: bad-rule\n"
        "    event: PreToolUse\n"
        "    reject: true\n"
        "    beforeApproval: false\n"
        "    action:\n"
        "      type: shell\n"
        "      command: echo no\n",
        encoding="utf-8",
    )
    assert _load_file(hook_file) == []
    assert "beforeApproval" in capsys.readouterr().err


async def _collect(agent, conv):
    return [ev async for ev in agent.run(conv)]
