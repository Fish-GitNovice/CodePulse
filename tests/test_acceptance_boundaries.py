"""Acceptance, refusal and tool projection must agree with actual capabilities."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from codepulse.acceptance import ArtifactContract
from codepulse.agent import Agent, PlanMode
from codepulse.agent.context import active_agent
from codepulse.conversation import Conversation
from codepulse.llm import ToolCallComplete
from codepulse.permission import PermissionEngine
from codepulse.tool import Result, new_default_registry
from codepulse.verification import CompletionTracker, task_status


@pytest.fixture
def agent(tmp_path):
    registry = new_default_registry(tmp_path)
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / "prefs", sandbox=registry.sandbox)
    provider = SimpleNamespace(model="offline", name="offline", context_window=65536)
    return Agent(provider, registry, cwd=str(tmp_path), permission_engine=engine)


@pytest.mark.parametrize("read,validate", [(False, False), (True, False), (False, True), (True, True)])
def test_available_checks(agent, read, validate):
    agent.allowed_tools = ["verify_task"] + ["read"] * read + ["validate_file"] * validate
    defs = agent._available_tool_definitions(PlanMode.NORMAL)
    item = next(d for d in defs if d["name"] == "verify_task")

    def kinds(schema):
        return schema["properties"]["checks"]["items"]["properties"]["kind"]["enum"]

    shown = kinds(item["input_schema"])
    assert ("file" in shown) == validate
    assert ("file_contains" in shown) == read
    assert ("json_value" in shown) == read
    assert ("presentation" in shown) == read
    assert "browser" not in shown and "tool_result" in shown
    assert "browser" in kinds(agent.registry.get("verify_task").parameters)


def test_runtime_names_missing_dependency(agent, tmp_path):
    agent.allowed_tools = ["verify_task", "read"]
    (tmp_path / "item.txt").write_bytes(b"ok")

    async def run():
        with active_agent(agent, Conversation()):
            return await agent.registry.execute("verify_task", {"checks": [
                {"kind": "file", "path": "item.txt"},
                {"kind": "file_contains", "path": "item.txt", "contains": "ok"},
            ]})

    result = asyncio.run(run())
    assert result.is_error and "validate_file" in result.content


def test_veto_covers_patch_targets_across_tools(agent):
    engine = agent.permission_engine
    args = {"patch": "*** Begin Patch\n*** Add File: a.txt\n+x\n*** Add File: b.txt\n+y\n*** End Patch"}
    engine.refuse_change("apply_patch", args)
    assert engine.check("apply_patch", args).effect == "deny"
    for name in ("./a.txt", "b.txt"):
        assert engine.check("write", {"content": "x", "path": name}).effect == "deny"
        assert engine.check("edit", {"path": name}).effect == "deny"
        assert engine.check("read", {"path": name}).effect == "allow"
    assert engine.check("run", {"command": "echo hi > a.txt"}).effect == "deny"
    assert engine.check("write", {"content": "x", "path": "c.txt"}).effect == "ask"
    engine.reset_turn_denials()
    assert engine.check("write", {"content": "x", "path": "b.txt"}).effect == "ask"


def recorded(tmp_path):
    (tmp_path / "entry").write_bytes(b"new")
    tracker = CompletionTracker(tmp_path)
    tracker.observe(ToolCallComplete("id", "write", {"path": "entry"}), Result("passed"), read_only=False)
    assert task_status(tracker.assessment()) == "partial"
    return tracker


@pytest.mark.parametrize("value", [False, None, "wrong bytes", 1, {"status": "passed"}])
def test_contract_requires_explicit_pass(agent, tmp_path, value):
    tracker = recorded(tmp_path)
    tracker.assess_contract(agent, ArtifactContract("payload", ("entry",), lambda _: value))
    assert task_status(tracker.assessment()) == "partial"


def test_contract_revision_and_scope(agent, tmp_path):
    tracker = recorded(tmp_path)
    contract = ArtifactContract("payload", ("entry",), lambda snapshot: snapshot["entry"] == b"new")
    tracker.assess_contract(agent, contract)
    assert task_status(tracker.assessment()) == "completed"
    (tmp_path / "entry").write_bytes(b"old")
    tracker.assess_contract(agent, contract)
    assert tracker.assessment()["acceptance"]["status"] == "stale"
    assert task_status(tracker.assessment()) == "partial"


def test_contract_does_not_clear_unrelated_or_blocked_operations(agent, tmp_path):
    tracker = recorded(tmp_path)
    tracker.observe(ToolCallComplete("other", "edit", {"path": "second"}), Result("ok"), read_only=False)
    tracker.assess_contract(agent, ArtifactContract("payload", ("entry",), lambda _: True))
    assert task_status(tracker.assessment()) == "partial"
    tracker.observe(ToolCallComplete("stop", "write", {"path": "third"}),
                    Result("no", True, "permission_denied"), read_only=False)
    assert task_status(tracker.assessment()) == "blocked"


def test_contract_respects_read_filter(agent, tmp_path):
    tracker = recorded(tmp_path)
    agent.tool_filter = lambda name: name != "read"
    tracker.assess_contract(agent, ArtifactContract("payload", ("entry",), lambda _: pytest.fail("read")))
    assert task_status(tracker.assessment()) == "partial"


def test_contract_exception_does_not_leak(agent, tmp_path):
    tracker = recorded(tmp_path)

    def broken(_):
        raise RuntimeError("private")

    tracker.assess_contract(agent, ArtifactContract("payload", ("entry",), broken))
    result = tracker.assessment()
    assert task_status(result) == "partial"
    assert "private" not in str(result)



def test_prior_grant_cannot_silently_undo_refusal(agent):
    engine = agent.permission_engine
    args = {"path": "session.txt", "content": "x"}
    engine.allow_for_session("write", args)
    assert engine.check("write", args).effect == "allow"
    engine.refuse_change("edit", {"path": "./session.txt"})
    assert engine.check("write", args).effect == "deny"
    engine.reset_turn_denials()
    assert engine.check("write", args).effect == "ask"
    engine.allow_once("write", args)
    assert engine.check("write", args).effect == "ask"
    engine.allow_for_session("write", args)
    assert engine.check("write", args).effect == "allow"


@pytest.mark.parametrize("decision", ["batch_unavailable", "tool_unavailable", "deny", "unavailable"])
def test_approval_scope(agent, decision):
    async def respond(request):
        return decision

    agent.permission_prompt = respond
    args = {"patch": "*** Begin Patch\n*** Add File: target.txt\n+x\n*** End Patch"}
    call = ToolCallComplete("one", "apply_patch", args)
    engine = agent.permission_engine
    request = engine.check("apply_patch", args)
    assert request.effect == "ask"
    result = asyncio.run(agent._handle_ask_decision(call, request, None, None))
    assert result.is_error
    assert ("用户拒绝" in result.content) == (decision == "deny")
    if decision.endswith("_unavailable"):
        assert result.code == decision
    expected = "deny" if decision == "deny" else "ask"
    assert engine.check("write", {"path": "target.txt", "content": "x"}).effect == expected


def test_receipt_invalidated_on_mutation_and_restore(agent, tmp_path):
    tracker = recorded(tmp_path)
    contract = ArtifactContract("payload", ("entry",), lambda _: True)
    tracker.assess_contract(agent, contract)
    tracker.observe(ToolCallComplete("more", "edit", {"path": "entry"}), Result("ok"), read_only=False)
    assert task_status(tracker.assessment()) == "partial"
    tracker.assess_contract(agent, contract)
    tracker.invalidate_restored_evidence()
    assert task_status(tracker.assessment()) == "partial"
